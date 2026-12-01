# Execution Contract

Read this before fan-out or routing. Use these shapes for worker output and state.

Context is not state. Shared state is these files, not the orchestrator's window.

## Terms

| Term | Meaning |
|---|---|
| recon | Bounded listing: items, shared resources, write locks, rubric, worker shape |
| cardinality | How many instances of a node run |
| ledger | The only runtime state for items. `ledger.jsonl` |
| parent return | `item_id`, `status`, `artifact_ref`, summary ≤ 3 lines |
| gate | `verify` or `approval`. A control stop, not data flow |
| write_lock | Single-writer bound on one path. Not an edge |
| fan-in | Join planned IDs with current ledger rows and item files |
| rubric | Shared success criteria for every item in the group |

## Readiness and completion

For every `requires` entry, check the current ledger row for `done`. Its `output_ref` must point to a valid item file for the current attempt with the expected `item_id` and `status: ok`. A group dependency requires every expected ID in that group. Use explicit item dependencies to let consumers start as individual results arrive.

For legacy v1 JSON, honor dependencies declared in either `requires` or `edges`, as the default plan validator does. Keep the stricter agreement check for new JSON handoffs. Phases show the topological levels of the active graph.

On a terminal child notification or inline completion, check each assigned file for the current attempt, including files from batched work. Use the assigned path, exact ID, and item schema to verify each result before applying the status mapping below. Ignore notices for earlier attempts or attempts already recorded. A missing, invalid, or stale result fails that item and blocks its consumers. Pending inputs and gates wait for their outcomes.

Count in-flight dispatches, running children, and completed children whose slots have yet to be released. Compare normalized write paths for overlap, including directories. Hold write reservations until the writer has stopped and its effects are checked. If a spawn or release is uncertain, hold the reservation and reconcile with the host before retrying. A confirmed capacity refusal with no child leaves the item pending. Wait for capacity before trying again.

## Routing

Declare the classifier, the exact string values it can return as `route`, the continuation for each value, and the check the paths share. Keep the classifier inline when it is a small lookup. Put `route` and its supporting evidence in the classifier's item file.

Before recording the classifier as `done`, the parent validates its item file, requires `ok`, and looks up its `route` in the declared table. A missing, ambiguous, or unlisted value fails the classifier item. Record the reason in the ledger and leave its `output_ref` empty.

Expand only the selected continuation. Bind the common join's `requires` to the selected outputs it reads. An explicitly empty continuation makes the join require the classifier and read its evidence. Fix the expected IDs for the affected join or gate from the selected path, then refresh the phase projection and readiness. Apply the same gates to the selected path.

## Artifact layout

Default root is workspace-relative. If the host already provides an artifact directory, use that as the root and keep the rest of the layout.

```text
artifacts/graph-orchestrator/<run-id>/
  ledger.jsonl
  items/<item-id>.json
  summaries/<batch-id>.json
```

`<run-id>` is a short timestamp, for example `20260826-1530`. Sanitize `<item-id>` for the filesystem: replace `/` with `__`.

Create the directories before the first dispatch. Check that assigned paths stay within `items/` and are unique across IDs. Assign a new path under `items/` for a retry, such as `items/attempt-2/<item-id>.json`. Read only the current `output_ref` when joining results.

## Parent return

Each worker returns only:

```text
item_id
status          # ok | failed | blocked
artifact_ref    # path to the item file
summary         # at most 3 lines; keep paths, names, quantities
```

The item body stays in the file.

## Item file

Every item in a cardinality group uses the same required keys. Add fields as needed for the group.

```json
{
  "item_id": "src/auth/foo.ts",
  "status": "ok",
  "findings": [],
  "evidence": [
    {
      "source": "src/auth/foo.ts:41-58",
      "claim": "handler skips the shared auth middleware"
    }
  ],
  "confidence": "high",
  "errors": []
}
```

| Field | Rule |
|---|---|
| `item_id` | Stable id, unique in the run, because `ledger.jsonl` keeps one line per item. File path, URL, or ticket id. |
| `status` | `ok` \| `failed` \| `blocked` |
| `findings` | Array. Empty array if none. Each finding should carry a severity if the group uses severity. |
| `evidence` | Array of `{source, claim}`. Claims without a source do not survive fan-in. |
| `confidence` | `high` \| `medium` \| `low` |
| `errors` | Array of strings. Empty on `ok`. |

`blocked` means a required input was missing, not that the worker crashed. `failed` means the worker ran and could not complete the item.

Batch summaries (`summaries/<batch-id>.json`) keep item ids, counts, and concrete findings. "Several files had issues" is not a summary.

## Ledger

The parent maintains `ledger.jsonl` with one current row per item. Workers write their assigned item files.

```json
{
  "item_id": "src/auth/foo.ts",
  "status": "pending",
  "attempt": 0,
  "input_refs": [],
  "output_ref": null,
  "evidence_refs": [],
  "error": null
}
```

| Field | Rule |
|---|---|
| `item_id` | Same id as the item file. |
| `status` | `pending` \| `running` \| `done` \| `failed` \| `blocked` |
| `attempt` | Increment on each dispatch. Starts at 0. |
| `input_refs` | Artifact paths this item needs. |
| `output_ref` | Path to the item file once written. |
| `evidence_refs` | Source locators worth keeping (`path:line`, URL). |
| `error` | Short error on `failed` / `blocked`, else `null`. |

### Status mapping

Worker `status` and ledger `status` are different vocabularies. Map them; do not copy the worker value onto the ledger.

| Moment / worker `status` | Ledger `status` |
|---|---|
| before first dispatch | `pending` |
| dispatch | `running`, `attempt += 1`, clear stale output and evidence refs and error |
| `ok` | `done`, set `output_ref` |
| `failed` | `failed`, set `output_ref` and `error` |
| `blocked` | `blocked`, set `output_ref` and `error` |
| invalid spawn or invalid or missing item file | `failed`, set `error`, clear `output_ref` |
| required input cannot be used | `blocked`, record the dependency and reason, leave `attempt` unchanged if undispatched |

At fan-in, use the expected IDs from the active plan and the ledger rows for that scope. Check each `output_ref` for an item file with the matching `item_id` and mapped `status`. Count valid item files as received. Count valid files with `ok` and ledger `done` as successful. Name missing, invalid, failed, and blocked IDs. An error row can explain a missing file. Record a verification verdict separately from these counts.

If `scripts/validate-results.py` is available, validate the expected IDs and JSONL built from the current item files. Otherwise, verify those IDs and item shapes directly. For required scopes, use the success check in `references/verification.md`.

## Optional local state

Use `scripts/run_graph.py` for an explicit, file-backed run. It needs Python 3.9+
and local POSIX file locks. The parent still makes the native calls in
[`codex-spawn.md`](codex-spawn.md). Use one stable session key for all runs
driven by that parent. Use an owner key for the current driver of this run.

```sh
python3 scripts/run_graph.py init plan.json --session-id session-1 --owner parent-1
python3 scripts/run_graph.py step <run-root> request.json
python3 scripts/run_graph.py export-ledger <run-root>
```

`init` prints the run root, run ID, epoch, and sequence. It writes a validated
plan revision under `plans/` and an atomic `ledger.jsonl` snapshot. The first
row is versioned run metadata. Each following row is an item. The same
definition and owner can retry an explicit `--run-root`. Use
`--item-ids items.json` when a legacy cardinality needs concrete IDs.
`export-ledger` projects the active items in the old row format and reports
an unavailable or changed success artifact as failed in that projection.

Every step takes `run_id`, `owner`, `owner_epoch`, `expected_seq`, and an
`events` array. Copy the sequence from the last receipt. The optional
`limit` caps subagents. `reserve: false` applies observations without
returning new work. A step commits before returning `dispatch` entries.
Only dispatch reservations from that successful reply. Each entry gives the
work directory, tier, input refs and exact output paths. Failed or uncertain
calls retain their assigned paths. Reuse the assigned paths only for that
attempt. Use absolute paths in the child brief and publish the item by
renaming a temporary file in the same directory.

| Event `type` | Required evidence or inputs |
| --- | --- |
| `spawned`, `running` | `reservation_id` and observed `agent_id`. Record `running` only when the host reports it. |
| `complete` | `reservation_id` and the matching child ID when delegated. Omit `error` on host success. The tool validates each assigned file and its current inputs. Set `effects_verified: true` after checking declared writes. |
| `closed` | `reservation_id` and `agent_id` after confirmed slot release. |
| `effects_verified` | `reservation_id` after the settled attempt's write effects are verified. |
| `refused` | `reservation_id` and `error` for a confirmed call that never started a child. Set `capacity: true` for a capacity refusal. |
| `uncertain` | `reservation_id` and `error` if start or termination cannot be confirmed. Hold its reservations and report the evidence gap. |
| `gate` | `before`, `kind` (`verify` or `approval`), `verdict` and an `evidence` reference. Approval follows verification for the same inputs. |
| `amend` | `expected_revision` from the current ledger header and the proposed v2 `plan`. |
| `retry` | `expected_revision` and a non-empty array of affected `items`. |
| `pause`, `resume` | Stop or reopen new reservations for this run. |
| `takeover` | A step with this event alone. Provide `new_owner` and an `evidence` reference that establishes the prior driver's stop. Use the last owner and epoch for the request, then use the new owner and epoch for subsequent steps. |
| `reconcile` | `reservation_id`, host `evidence` and `outcome` (`not_started`, `running`, `stopped`). Supply the matching `agent_id` if known. Set `closed: true` and `effects_verified: true` only with separate evidence for each release. |

Use `wait_ids` and `close` for host observations. Read `waiting` and
`reconcile` to diagnose blocked work. The run retains a closed child's write
claims until the parent verifies its effects. For a mutable checkout, use
scoped `reads` and `writes` in the plan. Declare `@git` when an inline
operation changes shared Git metadata. The parent checks actual effects
before acknowledging writes or performing irreversible work.

See [file-backed recovery](verification.md#file-backed-recovery) for owner
handover, uncertain calls, and invalidation of dependent items.

### Shared runs on this machine

Add `--shared` to `init` to register the run in
`~/.local/state/graph-orchestrator/`. Use the same session ID across this
parent's projects. Use distinct run IDs and independent artifact roots.
For a linked worktree, set `--project-root` to its actual checkout. The
dispatch entries carry the working directory to give each child.

The registry's `runs/open/` and `runs/history/` entries contain run identity
and a ledger location. The ledger binds its registry. Admission counts live
reservations from the open ledgers under one short lock.
`limits.json` accepts `{"global":8,"session":2,"sessions":{}}` and optional
overrides under `sessions`. Omitted limits use these defaults. Registered
runs using this same registry participate in the limits.

File and directory claims exclude overlapping writes across registered runs.
Separate worktrees can edit different checkout paths. Use `@git` to reserve
shared Git operations. Record a returned asynchronous worktree ID with
`type: worktree_operation`, `reservation_id`, and `operation_id`. Match
`operation_id` on completion and check the actual workspace before writes.
For a pending reservation that depends only on another session's release,
`step --wait 10` can check capacity while the parent waits. The command exits
after dispatch, a reason to return to the host, or its time limit.
