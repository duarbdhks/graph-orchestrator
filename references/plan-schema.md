# Machine-Readable Plan Format

The markdown `## Graph` in `SKILL.md` and this JSON are the same model. Phases in either format are a derived schedule of that graph, not a second source of truth.

Emit this JSON **only** when the plan is being handed to an external runner: a scheduler, a CI job, another agent. For a human reader it's noise; use the markdown graph in `SKILL.md` instead.

Important: nothing in this schema executes on its own. Fields like `max_concurrency` are instructions *to a runner you have written*. If no such runner exists, omit runner-enforced fields rather than emitting values that imply a scheduler is enforcing them.

Worker item shape, parent return, and ledger fields live in `references/execution-contract.md`. Do not duplicate them here.

Resolve any routes in the host first. Hand off the selected pending graph and its gates. If work already ran, supply its validated artifact paths in `reads` for each pending consumer. Use `requires` for producers in the handoff.

For v1 handoffs, build `requires` and `edges` from the same dependencies and derive `phases` from that graph. Run `scripts/validate-plan.py --strict-dependencies <plan.json>` to check agreement. The default v1 invocation checks the union of `requires` and `edges`.

## Legacy plans (v1)

The example below is a complete, validator-accepted graph with a derived phase schedule. The approval gate is a control stop, not a data dependency.

```json
{
  "goal": "Audit 60 handlers, draft an email, then send only after approval",
  "nodes": [
    {
      "id": "recon",
      "description": "List targets and shared resources",
      "requires": [],
      "cardinality": 1,
      "executor": "inline",
      "tier": "fast"
    },
    {
      "id": "read_handler",
      "description": "Read one handler",
      "requires": [
        "recon.output"
      ],
      "cardinality": 60,
      "executor": "subagent",
      "tier": "standard"
    },
    {
      "id": "read_middleware",
      "description": "Read shared middleware",
      "requires": [
        "recon.output"
      ],
      "cardinality": 1,
      "executor": "subagent",
      "tier": "standard"
    },
    {
      "id": "classify_endpoint",
      "description": "Classify one endpoint's auth posture",
      "requires": [
        "read_handler.output",
        "read_middleware.output"
      ],
      "reads": [
        "src/api/handlers",
        "src/auth/middleware.ts"
      ],
      "writes": [],
      "output_schema": [
        "item_id",
        "status",
        "findings",
        "evidence",
        "confidence",
        "errors"
      ],
      "risk": "low",
      "cardinality": 60,
      "executor": "subagent",
      "tier": "standard"
    },
    {
      "id": "draft_email",
      "description": "Consolidate verified findings into an email",
      "requires": [
        "classify_endpoint.output"
      ],
      "cardinality": 1,
      "executor": "inline",
      "tier": "standard"
    },
    {
      "id": "send_email",
      "description": "Send only after human approval",
      "requires": [
        "draft_email.output"
      ],
      "cardinality": 1,
      "executor": "inline",
      "tier": "strongest",
      "risk": "high"
    }
  ],
  "edges": [
    {
      "from": "recon",
      "to": "read_handler",
      "reason": "Read only the identified target handlers"
    },
    {
      "from": "recon",
      "to": "read_middleware",
      "reason": "Read the shared resource discovered in recon"
    },
    {
      "from": "read_handler",
      "to": "classify_endpoint",
      "reason": "Classification consumes each handler"
    },
    {
      "from": "read_middleware",
      "to": "classify_endpoint",
      "reason": "Classification consumes middleware defaults"
    },
    {
      "from": "classify_endpoint",
      "to": "draft_email",
      "reason": "Email summarizes the verified findings"
    },
    {
      "from": "draft_email",
      "to": "send_email",
      "reason": "Send consumes the approved draft"
    }
  ],
  "constraints": [
    {
      "type": "concurrency",
      "resource": "github_api",
      "limit": 5
    },
    {
      "type": "write_lock",
      "resource": "src/auth/middleware.ts",
      "limit": 1
    }
  ],
  "gates": [
    {
      "type": "verify",
      "before": "draft_email"
    },
    {
      "type": "approval",
      "before": "send_email"
    }
  ],
  "phases": [
    {
      "phase": 0,
      "mode": "inline",
      "nodes": [
        "recon"
      ]
    },
    {
      "phase": 1,
      "mode": "parallel",
      "nodes": [
        "read_handler",
        "read_middleware"
      ],
      "batch_size": 20
    },
    {
      "phase": 2,
      "mode": "parallel",
      "nodes": [
        "classify_endpoint"
      ],
      "batch_size": 20
    },
    {
      "phase": 3,
      "mode": "inline",
      "nodes": [
        "draft_email"
      ]
    },
    {
      "phase": 4,
      "mode": "inline",
      "nodes": [
        "send_email"
      ]
    }
  ],
  "artifacts": {
    "root": "artifacts/graph-orchestrator/<run-id>",
    "ledger": "artifacts/graph-orchestrator/<run-id>/ledger.jsonl"
  },
  "consolidation": {
    "layers": [
      {
        "inputs": 60,
        "batch_size": 20,
        "outputs": 3
      },
      {
        "inputs": 3,
        "batch_size": 3,
        "outputs": 1
      }
    ],
    "completeness_check": "ledger expected ids vs received ids; list any missing by id"
  },
  "verification": {
    "stages": [
      "deterministic",
      "semantic",
      "sampling"
    ],
    "method": "re-derive from source",
    "scope": "all Critical findings, every High finding that would change the recommendation, and at least one item stage 2 did not re-derive"
  }
}
```

## Field notes

**`description`**. State the node's responsibility and how to check its output.

**`requires`**: previous outputs this node consumes, as `node_id.output` or `node_id`. This is the data dependency. If you cannot name what flows, there is no edge.

**`reads` / `writes`**: resources, not other nodes. Two nodes that write the same path need a `write_lock` constraint, not a fake sequencing edge, unless one consumes the other's output.

**`output_schema`**: names the item file keys. It does not name the parent return. Uniform shape across a cardinality group is what makes fan-in cheap. Keep the keys in `references/execution-contract.md`.

**`risk`**: `low` \| `medium` \| `high`. High-risk nodes sit behind verification and, if irreversible, an approval gate.

**`cardinality`**: how many instances of this node run. Lets a runner size batches without inspecting inputs.

**`edges`**: data dependencies only. `from` / `to` must be node ids. `reason` is required. Writing the reason is what catches phantom edges.

**`constraints`**: scheduler bounds, not edges. `type` is `concurrency` or `write_lock`. A rate limit of 5 is `concurrency` on that API, not `A → B`.

**`gates`**: control stops. `type` is `verify` or `approval`. `before` is the node that must not run until the gate passes. A runner that cannot pause for approval must not be handed a plan containing one.

**`artifacts`**: where workers write. Layout is in `references/execution-contract.md`.

**`batch_size`**: cap it at the binding constraint, not at an aspirational number.

**`executor`**: `"inline"` or `"subagent"`. Irreversible nodes, recon, and final synthesis are always `"inline"`; high-cardinality independent nodes are usually `"subagent"`.

**`tier`**: `"fast"`, `"standard"`, or `"strongest"`. A tier name, never a model ID. Use `fast` for independent verification and `strongest` for final judgment after verification.

On Codex, `tier` stays in the plan. Spawn still uses `agent_type="default"` plus explicit `model` and `reasoning_effort`. Do not put a semantic agent type in the plan. Mapping: `references/codex-spawn.md`.

**`verification.stages`**: the three-stage procedure in `references/verification.md`. Do not replace it with "top 5 findings" unless that is only the semantic budget inside that procedure.

**Omit rather than fabricate.** No `timeout_seconds` unless something enforces timeouts. No runner `retry` field unless something retries. Ledger `attempt` is file state, not a promise that a scheduler will retry. A spec that describes infrastructure you don't have is worse than a shorter honest one.

## Execution plans (v2)

Set `schema_version` to `2`. Each node `id` is a unique, concrete item ID and can contain dots. `requires` contains producer IDs as `{"id": "collect.01"}` objects with an optional non-blank `reason`. References must resolve exactly. Duplicate references and cycles are invalid. The runner reads dependencies from `requires`. Viewers can derive `edges` and `phases` from it.

```json
{
  "schema_version": 2,
  "nodes": [
    {
      "id": "collect.01",
      "writes": ["reports/auth.json"],
      "resources": ["github_api"]
    },
    {
      "id": "publish.01",
      "executor": "inline",
      "requires": [{"id": "collect.01", "reason": "Publish the collected report"}],
      "reads": ["reports/auth.json"]
    }
  ],
  "gates": [{"type": "approval", "before": "publish.01"}],
  "constraints": [
    {"type": "concurrency", "resource": "github_api", "limit": 2},
    {"type": "write_lock", "resource": "reports/auth.json", "limit": 1}
  ]
}
```

- Use `goal` for the run's display title and each node's `description` for its task name. A non-blank v1 goal carries through import.
- `executor` defaults to `subagent` and accepts `inline`. `tier` defaults to `standard` and accepts `fast` and `strongest`.
- `requires`, `reads`, `writes`, and `resources` default to empty arrays. The last three contain non-blank, trimmed, printable strings. A node lists each resource once. IDs and the optional `batch` label use the same string rules. `description` is optional text.
- `gates` defaults to an empty array. Each `verify` or `approval` gate names a known `before` node. Each pair of gate type and target is unique. An `approval` target must use the `inline` executor.
- `constraints` defaults to an empty array. Each pair of `type` and `resource` is unique. A `concurrency` limit is a positive integer and applies to nodes that list the resource in `resources`. A `write_lock` has a limit of `1` and declares a single-writer path. The runner resolves path scope from node `reads` and `writes`.

Run `scripts/validate-plan.py <plan.json>` to validate v2. Both CLI modes use the same v2 checks.

### Importing v1

The runner first applies the default v1 validator, including phase checks when phases are present. The importer accepts either dependency representation on its own. If `edges` is an array and any node declares `requires`, the two dependency sets must agree. An explicit empty array counts as a declaration. Dependencies keep the reason from the first v1 edge for each producer and consumer pair.

Supply `item_ids` separately as a map from v1 node IDs to arrays of concrete item IDs. Each supplied array must match the node's `cardinality`. A node with cardinality above one needs its own array. A singleton defaults to its v1 node ID. Every group dependency expands to all producer item IDs, and every gate targets all items in its v1 target group. The normalized plan contains `nodes`, `gates`, `constraints`, and `schema_version: 2`.
