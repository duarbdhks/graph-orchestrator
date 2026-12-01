<p align="center">
  <img src="assets/banner.png" alt="Graph Engineering" width="100%" />
</p>

**A skill that plans multi-step work as a dependency graph instead of a linear chain.**

The skill tells the parent which work can run in parallel, which outputs unlock later work, where to write results, and where to wait for human approval.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

---

## The problem

Give an agent a big task ("audit these 60 files", "research these 30 companies") and it narrates a chain: first this, then this, then this. Two things go wrong.

1. **Context burns linearly.** By item 40, the context window is full of items 1 through 39. The first fifteen items get careful treatment, the last twenty get a sentence each. You won't notice, because the output still *looks* complete.
2. **Independent work runs sequentially.** Most "and then"s in a plan are narration, not dependency. The steps could have fanned out. Instead they queue.

Workers write item results to artifacts. The parent checks the ledger and gates before dispatch. Each validated completion can make its consumers ready while unrelated work is still running. Phases show the graph's topological levels for review.

## What a run looks like

Ask for something like *"audit all 60 endpoint handlers in src/api for auth issues and email me the critical findings"* and the skill reconnoiters just enough to name the items, then writes a graph and derives a schedule:

```
Recon     items, shared middleware, write locks, rubric, output shape     inline
Fan-out   60 handler audits, fresh context per batch                      subagents
          each worker writes an item file; parent keeps refs
Join      layered consolidation; completeness from the ledger             60 in, 60 out
Synthesize prioritized remediation                                        inline
Verify    deterministic + semantic + sample; fail → node-local redo       fast, fresh context
Judge     final judgment of verified output                               strongest, fresh context
Draft     email                                                           inline
Gate      HUMAN APPROVAL                                                  exact action, scope, cost
```

Recon is bounded, the join is layered so detail survives, verification can't ratify its own synthesis, and the irreversible send waits for a human. The worked graph behind this picture is in [`references/best-practices.md`](references/best-practices.md). The agent procedure is [`SKILL.md`](SKILL.md).

## Install

With the [skills](https://github.com/vercel-labs/skills) CLI:

```bash
npx skills add https://github.com/duarbdhks/graph-orchestrator
```

Or copy the repo into your agent's skills directory as `graph-orchestrator`. The directory name must match the skill `name` in `SKILL.md`.

```bash
git clone https://github.com/duarbdhks/graph-orchestrator
cp -r graph-orchestrator <your-agent-skills-dir>/graph-orchestrator
```

For a single project instead of globally, use a project-local skills folder your host already loads.

Verify it loaded:

```bash
head <your-agent-skills-dir>/graph-orchestrator/SKILL.md
```

## When it triggers

See the `description` field in `SKILL.md`. That is the only trigger list.

It deliberately does not trigger on everything. A five-step task where each step genuinely feeds the next is a chain, and drawing it as a graph adds nothing.

## Host tools

The parent uses the available host tools to run ready nodes. It can use batch returns or execute inline when child tools are limited. See the [execution contract](references/execution-contract.md).

For actual DAG runs on supported local hosts, the skill validates a v2 Plan,
initializes its ledger, and registers the run before dispatch. Each run uses
a separate user-private directory under `~/.local/state/graph-orchestrator/artifacts/`.
Ask for a private run to use a local ledger without registering it. The
[execution contract](references/execution-contract.md#local-runs) covers local
requirements and the reported host-only fallback. The
[JSON plan schema](references/plan-schema.md#execution-plans-v2) describes v2.

On Codex, graph tiers stay in the plan. Subagents spawn as `default` with an explicit model and effort. See the [Codex spawn mapping](references/codex-spawn.md).

## View a run

If the local launcher is available, `graph-dashboard` opens the live shared
run list in Chrome. Select a run to see its progress, blockers, and DAG.
The DAG starts fitted to the screen. Choose a task for its full name and
dependency details, or use the task list on a narrow screen. Light pulses
follow dependencies when a result becomes available or you select a path.

```bash
graph-dashboard
graph-dashboard status
graph-dashboard stop
```

From the skill directory, run the Python viewer without a run path to see
the same shared registry.

```bash
python3 scripts/view_run.py --watch
```

To view one run, including a private run, pass the `run_root` from its receipt.

```bash
python3 scripts/view_run.py /path/to/run --once
python3 scripts/view_run.py /path/to/run --watch
```

Open the printed HTML file in Chrome. `--once` writes a snapshot. Keep
`--watch` running in the foreground for live updates and press Ctrl+C to
stop it. The publisher reads the Plan and Ledger and updates only the local
display files. Chrome pauses polling in hidden tabs and reads the latest
snapshot when a tab becomes visible.

## Repo structure

```
graph-orchestrator/
├── assets/banner.png                 # banner
├── SKILL.md                          # the skill, start here
├── references/
│   ├── execution-contract.md         # artifacts, worker shape, ledger
│   ├── verification.md               # three-stage verification
│   ├── best-practices.md             # worked graph, failure modes, sizing
│   ├── plan-schema.md                # JSON plan format for external runners
│   └── codex-spawn.md                # Codex spawn mapping
├── evals/
│   ├── trigger-cases.json            # should / should-not trigger queries
│   └── behavior-cases.md             # expected agent behavior
├── scripts/
│   ├── validate-plan.py              # cycle, missing refs, duplicate ids
│   └── validate-results.py           # expected vs received ids, item schema
├── README.md
└── LICENSE
```

`SKILL.md` is intentionally short. It gets loaded into the model's context, so every line has to earn its place. The references load only when needed.

## License

[MIT](LICENSE)
