#!/usr/bin/env python3
"""Interactively send settled run records to the macOS Trash."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Literal, NamedTuple

import run_registry as registry
from run_graph import Snapshot, load_snapshot, locked, registered
from view_run import READ_ERRORS, project_run


TRASH = Path("/usr/bin/trash")
THREE_DAYS = 72 * 60 * 60
FINISHED = ("completed", "failed")
Mode = Literal["one", "older", "all"]
ARTIFACT = re.compile(r"[0-9a-f]{64}\.json")
ATTEMPT = re.compile(r"attempt-[1-9][0-9]*")


class Run(NamedTuple):
    ref: Path
    root: Path
    snapshot: Snapshot
    view: dict


class Outcome(NamedTuple):
    removed: bool
    failed: bool
    message: str


def reference_root(ref: Path) -> Path:
    if not ref.is_file() or ref.resolve() != ref:
        raise ValueError("invalid reference path")
    path = Path(registry.read_ref(ref)["run_root"])
    if path.resolve() != path:
        raise ValueError("invalid run path")
    return path


def load_run(root: Path, ref: Path, now: float) -> Run:
    path = reference_root(ref)
    snapshot = load_snapshot(path)
    if registered(path, snapshot.header, root) != ref:
        raise ValueError("invalid run registration")
    view, _ = project_run(path, snapshot, now)
    return Run(ref, path, snapshot, view)


def list_runs(root: Path, now: float) -> tuple[list[Run], int]:
    runs, unreadable = [], 0
    for ref in registry.paths(root, missing_ok=True):
        try:
            runs.append(load_run(root, ref, now))
        except READ_ERRORS:
            unreadable += 1
    runs.sort(key=lambda run: (run.view["project"], run.view["title"], run.ref.name))
    return runs, unreadable


def age(stamp, now: float) -> float:
    return now - stamp if type(stamp) in (int, float) and math.isfinite(stamp) else -1


def eligible(run: Run, now: float, mode: Mode) -> bool:
    header = run.snapshot.header
    reservations = header["reservations"]
    if header["lifecycle"] in FINISHED:
        if reservations or (mode != "one" and run.view["state"] not in ("done", "failed")):
            return False
        return mode != "older" or age(header.get("updated_at"), now) >= THREE_DAYS
    if mode != "one" or run.view["state"] != "unknown":
        return False
    if age(header.get("updated_at"), now) < 60:
        return False
    observation = header.get("observed_at")
    if observation is not None and age(observation, now) < 60:
        return False
    return all(
        item["executor"] == "inline" and item["state"] == "prepared"
        and not item["slot"] and not item["claims"]
        and item.get("agent_id") is None and item.get("operation_id") is None
        for item in reservations.values()
    )


def contains(folder: Path, path: Path) -> bool:
    if path.is_relative_to(folder):
        return True
    if not folder.exists():
        return False
    identity = folder.stat()
    for part in (path, *path.parents):
        try:
            if os.path.samestat(identity, part.stat()):
                return True
        except FileNotFoundError:
            continue
    return False


def overlaps(a: Path, b: Path) -> bool:
    return contains(a, b) or contains(b, a)


def regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def artifact_directory(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink() and all(
        ARTIFACT.fullmatch(file.name) and regular_file(file) for file in path.iterdir()
    )


def managed_folder(registry_root: Path, run: Run) -> bool:
    if run.root.parent != registry_root / "artifacts":
        return False
    try:
        info = run.root.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            return False
        for key in ("checkout", "project_id"):
            if overlaps(run.root, Path(run.snapshot.header[key]).resolve()):
                return False
        for entry in run.root.iterdir():
            if entry.name in (".lock", "ledger.jsonl", "plan.json") and regular_file(entry):
                continue
            if entry.name == "plans" and artifact_directory(entry):
                continue
            if entry.name == "items" and entry.is_dir() and not entry.is_symlink() and all(
                ATTEMPT.fullmatch(attempt.name) and artifact_directory(attempt) for attempt in entry.iterdir()
            ):
                continue
            return False
        return True
    except READ_ERRORS:
        return False


def shared_folder(registry_root: Path, run: Run) -> bool:
    try:
        others = (reference_root(ref) for ref in registry.paths(registry_root) if ref != run.ref)
        return any(overlaps(run.root, path) for path in others)
    except READ_ERRORS:
        return True


def lock_file(path: Path) -> Path:
    if not path.is_file() or path.resolve() != path:
        raise ValueError("invalid lock file")
    return path


def trash(path: Path) -> bool:
    try:
        result = subprocess.run([str(TRASH), "-s", str(path)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return result.returncode == 0 and not (path.exists() or path.is_symlink())
    except OSError:
        return False


def clean_run(root: Path, preview: Run, *, mode: Mode, move_files: bool) -> Outcome:
    skipped = Outcome(False, False, "등록 또는 진행 상태가 바뀌어 건너뛰었습니다.")
    try:
        with locked(lock_file(root / "admission.lock")):
            if reference_root(preview.ref) != preview.root:
                return skipped
            with locked(lock_file(preview.root / ".lock")):
                now = time.time()
                current = load_run(root, preview.ref, now)
                if (current.root != preview.root or current.snapshot.header != preview.snapshot.header
                        or current.view["state"] != preview.view["state"] or not eligible(current, now, mode)):
                    return skipped
                safe_folder = move_files and managed_folder(root, current) and not shared_folder(root, current)
                if not trash(current.ref):
                    return Outcome(False, True, "목록 기록을 휴지통으로 옮기지 못했습니다. 실행 파일은 유지했습니다.")
                if not move_files:
                    return Outcome(True, False, "목록에서 제거 · 파일 유지")
                if not safe_folder:
                    return Outcome(True, True, f"목록에서 제거했습니다. 안전 범위를 다시 확인할 수 없어 실행 폴더를 유지했습니다. {str(current.root)!r}")
                if not trash(current.root):
                    return Outcome(True, True, f"목록에서 제거했습니다. 휴지통 이동에 실패한 실행 파일은 여기 있습니다. {str(current.root)!r}")
                return Outcome(True, False, "실행 기록과 파일을 휴지통으로 옮겼습니다.")
    except FileNotFoundError:
        return skipped
    except READ_ERRORS:
        return Outcome(False, True, "원장 또는 잠금을 확인할 수 없어 건너뛰었습니다.")


def description(run: Run) -> str:
    view = run.view
    name = f'{view["project"]} · {view["title"]} · {view["done"]}/{view["total"]} 완료'
    try:
        updated = datetime.fromtimestamp(run.snapshot.header.get("updated_at")).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OverflowError, OSError):
        updated = "시각 미확인"
    name += f" · 마지막 기록 {updated}"
    if run.snapshot.header["lifecycle"] not in FINISHED:
        return name + " · 세션 종료 확인 필요"
    return name


def interactive(root: Path, *, all_finished: bool = False) -> int:
    mode: Mode = "all"
    if not all_finished:
        print("1. 실행 하나 지우기\n2. 3일 지난 기록 지우기\n3. 완료·실패 기록 모두 지우기")
        choice = input("번호 선택 [Enter 취소] ").strip()
        if not choice:
            return 0
        modes: dict[str, Mode] = {"1": "one", "2": "older", "3": "all"}
        if choice not in modes:
            print("1, 2 또는 3을 입력하세요.")
            return 2
        mode = modes[choice]
    now = time.time()
    runs, unreadable = list_runs(root, now)
    choices = [run for run in runs if eligible(run, now, mode)]
    if unreadable:
        print(f"확인할 수 없는 기록 {unreadable}건을 건너뛰었습니다.")
    if not choices:
        print({
            "older": "3일 지난 완료·실패 기록이 없습니다.",
            "all": "정리할 완료·실패 기록이 없습니다.",
            "one": "정리할 수 있는 실행이 없습니다. 진행 중이거나 예약이 남은 실행은 보호됩니다.",
        }[mode])
        return 0
    names = [description(run) for run in choices]
    duplicates = Counter(names)
    labels = {run.ref: name if duplicates[name] == 1 else f"{name} · {run.ref.stem}"
              for run, name in zip(choices, names)}
    if mode == "one":
        for index, run in enumerate(choices, 1):
            print(f"{index}. {labels[run.ref]}")
        pick = input("실행 번호 [Enter 취소] ").strip()
        if not pick:
            return 0
        if not pick.isdecimal() or not 1 <= int(pick) <= len(choices):
            print("목록에 있는 번호를 입력하세요.")
            return 2
        choices = [choices[int(pick) - 1]]
    print(f"정리할 실행 {len(choices)}건")
    actions = [(run, managed_folder(root, run) and not shared_folder(root, run)) for run in choices]
    for run, move_files in actions:
        action = "목록 기록과 실행 폴더를 휴지통으로 이동" if move_files else "목록에서 제거 · 파일 유지"
        print(f"- {labels[run.ref]}\n  {action}")
        if move_files:
            print(f"  {str(run.root)!r}")
    question = "위 실행을 정리할까요?"
    if mode == "one" and choices[0].snapshot.header["lifecycle"] not in FINISHED:
        question = "이 세션이 종료됐고, 위 실행을 정리할까요?"
    if input(question + " [y/N] ").strip().casefold() not in ("y", "yes", "예"):
        print("취소했습니다.")
        return 0
    completed = failed = 0
    for run, move_files in actions:
        result = clean_run(root, run, mode=mode, move_files=move_files)
        print(f'{run.view["title"]} · {result.message}')
        completed += result.removed
        failed += result.failed
    print(f"목록에서 제거 {completed}건 · 건너뜀 {len(choices) - completed}건")
    return 1 if failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry-root", type=Path, default=registry.default_root())
    parser.add_argument("--all", action="store_true", dest="all_finished",
                        help="preview all completed and failed runs before confirming cleanup")
    args = parser.parse_args(argv)
    if sys.platform != "darwin" or not TRASH.is_file():
        print("macOS 휴지통을 사용할 수 있는 환경에서 실행하세요.", file=sys.stderr)
        return 2
    if not sys.stdin.isatty():
        print("정리할 항목을 확인할 수 있는 터미널에서 실행하세요.", file=sys.stderr)
        return 2
    try:
        return interactive(args.registry_root.resolve(), all_finished=args.all_finished)
    except EOFError:
        print("\n취소했습니다.")
        return 0
    except KeyboardInterrupt:
        print("\n정리를 중단했습니다. 이동한 항목은 휴지통에서 확인하세요.")
        return 130
    except READ_ERRORS:
        print("실행 목록을 읽을 수 없습니다.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
