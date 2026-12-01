# Codex spawn mapping

Read this before a Codex fan-out. `SKILL.md` keeps `tier` as a plan field.
This file is the host mapping. Other hosts ignore it.

Use the native tools listed in the current turn. Check which tools can spawn
with overrides, report a completed child, and release its slot.

## Contract

Pass these fields when spawning a Codex subagent.

```text
agent_type = default
task_name = <graph role>
fork_turns = none
model = <resolved below>
reasoning_effort = <resolved below>
```

Include the graph role in the prompt. For isolated writes, give the child its
worktree path and have it check `pwd` and `git rev-parse --show-toplevel`
before editing. `fork_turns` controls conversation context.

A spawn that omits `model` or `reasoning_effort` is invalid on Codex. Record that spawn on the ledger as `failed` with `error` set, and do not leave the row `running`. The row is in `references/execution-contract.md`.

## Completion and slot release

Keep the `agent_id` returned by `spawn_agent` with its attempt. When available,
call `wait_agent` with the active IDs in `targets` and a supported `timeout_ms`.
It can return as soon as one child finishes. On timeout, retain the children's
reservations. For each terminal child, check its item files and call
`close_agent`. Count a completed child against the slot limit until close is
confirmed. If individual completions are unavailable, use the [host fallback](../SKILL.md#execute).

## Mapping

Read `~/.codex/AGENTS.md` and the YAML in `~/.codex/pstack-models.md` before
dispatch. Resolve each tier through the matching selection in that policy.

| Graph tier | Use | YAML selection |
|---|---|---|
| `fast` | mechanical checks, exploration, blast-radius, test writing, independent verification | `defaults.evidence` |
| `standard` | per-item work | `roles["feature, refactoring"]` |
| `strongest` | architecture, final judgment after verification | `defaults.judgment` |

Immediately before each dispatch batch, run `ocx status --json` and
`ocx agent status --json` fresh, once each, using the global policy's exact
five-second Perl wrapper. Apply those responses only to that batch.
Use an explicit user pair if supplied. Otherwise use valid OpenCodex injection
unchanged for each OCX selection, or its complete configured fallback when
injection is unavailable. Check support against the active spawn contract.
If the policy or the selected pair is unusable, report the issue and stop
that dispatch.

Record the tier, requested pair, and source before dispatch. Report fallback
reasons once per batch. Use the child's final `turn_context` for the actual
pair, via `route.mjs verify` when available. Report differences and use
`unknown` when the receipt is unavailable. OpenCodex owns post-dispatch
compatibility fallback.

Unlisted per-item work uses `standard`; unlisted verification uses `fast`.
Reserve `strongest` for a separate final judge. Tiers and independent roles
remain distinct even when their resolved models are identical.

The parent owns integration, irreversible actions, and the final answer.

## Forbidden

Use `agent_type=default`. Semantic types such as `reviewer`,
`sol_advisor_sol_reviewer`, `explorer`, and `worker` may override this mapping
with their own model and effort.
