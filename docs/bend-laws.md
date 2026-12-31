# Bend Laws Design

## One-way flow

Laws flow from the law author to the code, never back. The system separates two roles:

1. **Law author** writes `api.bend` (function signatures with `?TODO` bodies) and `LAWS.bend` (imports `./api.bend`, states laws) in their own workspace. The author never sees project code.

2. **Builder** fills in `api.bend` bodies and writes `PROOF.bend`. The builder may not change the contract signatures nor `LAWS.bend`.

Glance copies the author's files into the project, then the builder's files replace/augment them. The builder's `PROOF.bend` is verified with `bend PROOF.bend --check-only`.

## Two roles, separate workspace

The law author operates in an isolated workspace (path under `$GLANCE_STATE/laws/<task_id>`). This workspace contains only `api.bend` and `LAWS.bend`. Glance copies these files into the project root via `handoff()`. The builder then works in the project directory, filling `api.bend` and writing `PROOF.bend`.

## Contract signature check

Before handoff, glance checks that the builder's `LAWS.bend` is compatible with the existing project `LAWS.bend` using `contract_violations`. The builder's laws must not remove or change existing laws — adding new laws is allowed. The signature of each `def` in `api.bend` must match between contract and real code.

## No channel from builder to law author

There is no feedback channel from the builder to the law author. The author only sees the task text and writes `api.bend` + `LAWS.bend` from scratch. If the builder's laws violate the contract, the dispute goes to the user who edits the task text and a fresh law author rewrites. Existing code is adapted to a contract written from the task.

## --verdict needs Lean 4.34.0 kernel

The `--verdict` flag for `bend X.bend --verdict` requires a Lean 4.34.0 kernel, which is not yet packaged. This is a future step.

## Integration with org-model branch

Integration with the org-model branch's `accept_task`/`finish_task` is a later step. The current implementation uses a standalone workspace model.