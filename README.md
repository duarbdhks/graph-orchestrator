# Graph Orchestrator

![Graph Orchestrator. A capybara conductor guides three paths toward a shared result.](assets/graph-orchestrator-banner.webp)

An agent skill that runs each task as soon as its inputs are verified. In a docs review, link findings can start coming together while another agent is still checking the examples.

[Quick start](#quick-start) · [How work moves](#how-work-moves) · [Local dashboard](#view-a-run) · [MIT license](LICENSE)

## Quick start

### Install

Use the [skills CLI](https://github.com/vercel-labs/skills) and select your agent:

~~~bash
npx skills add https://github.com/duarbdhks/graph-orchestrator
~~~

You can also copy this repository into a skill directory your agent already loads. Keep the folder named `graph-orchestrator` with `SKILL.md` at its root.

### Try it in Codex

Paste this into a project with a `docs/` directory:

~~~text
Use $graph-orchestrator to review docs/.
Check links and outdated examples in parallel.
Combine the findings after both checks finish, and tell me which files you reviewed.
Keep the review read-only.
~~~

Use it for a review across several packages, a batch migration, or research with independent sources. A typo fix or a task with one straight sequence is a good fit for inline work.

## How work moves

~~~mermaid
flowchart LR
    scope["Scope docs"] --> links["Check links"]
    scope --> examples["Review examples"]
    links --> link_report["Summarize links"]
    examples --> example_report["Summarize examples"]
    link_report --> verify["Verify report"]
    example_report --> verify
~~~

If the link check finishes first, its summary can start as soon as that result passes validation. The final report waits for both summaries.

| Decision | Rule |
| --- | --- |
| Can this start? | The prerequisite outputs it actually reads are ready and verified. |
| Can these tasks run together? | The current slot limits and file-write locks allow it. |
| What did we cover? | Item files and the run ledger show what finished, failed, or still needs attention. |
| Can this action go ahead? | An explicit approval gate can stop the workflow before an irreversible action. |

The parent uses the tools available in the host, including subagents where supported. On a supported local host, DAG runs use a file-backed ledger and register with the shared viewer by default. Ask for a private run to keep its ledger out of the shared list.

## View a run

![Local dashboard showing two projects, a four-task dependency graph, and a run waiting for a shared file.](assets/graph-orchestrator-dashboard.webp)

In this live capture from a two-session Codex test, one run has completed three of four tasks. The other is waiting for the file being updated.

From the directory containing `SKILL.md`, start the viewer:

~~~bash
python3 scripts/view_run.py --watch
~~~

Open the printed HTML path in Chrome. Select a run to see its graph, progress, and blockers. Select a task for its full title, prerequisites, and result links when available.
If you already have a `graph-dashboard` launcher, it opens the same shared viewer.

The viewer uses local files and Python 3.9+. Keep the command running for live updates, or use `--once` for a snapshot. To see a single run, including a private one, pass its `run_root`:

~~~bash
python3 scripts/view_run.py /path/to/run --watch
~~~

### Clean up run records on macOS

Run `graph-dashboard clean` with the local launcher, or run
`python3 scripts/clean_runs.py` from the skill directory. Pick one ended
run or preview completed and failed records at least 72 hours old. The
menu lists what will be moved before it asks for confirmation.

Use `graph-dashboard clean all` (or `python3 scripts/clean_runs.py --all`)
to go straight to the preview of completed and failed runs of any age.

A run with no recent status needs your confirmation that its session
ended. Held agent slots, file claims, or an unresolved operation protect
the run. Cleanup moves its registration and dedicated run folder to the
macOS Trash. Custom folders and folders with other files keep their contents.

## Project docs

- [Skill instructions](SKILL.md) · [Execution contract](references/execution-contract.md) · [Plan schema](references/plan-schema.md)
- [Worked examples](references/best-practices.md) · [Verification](references/verification.md) · [Codex model routing](references/codex-spawn.md)
- [Trigger cases](evals/trigger-cases.json) · [Behavior cases](evals/behavior-cases.md)

## License

[MIT](LICENSE). This project builds on [Graph Engineering](https://github.com/VineeTagarwaL-code/graph-engineering).
