# Goals-driven projects (draft design)

The user does not direct agents task by task. The user writes and edits **one project
description**, plus answers to project questions. Everything agents do is derived
from that description. The description is the single source of truth for work, for
checks, and for deciding whether something may be deleted.

This document describes the data layer in `glance/org.py`. Wiring it into the agent
loop (tools, dispatcher, prompts) is a separate step.

## 1. The description is a versioned spec

A project's description is stored as a version history in
`project["spec"] = {"versions": [{"v": 1, "ts": <time>, "text": "..."}, ...]}`.
`project["description"]` always mirrors the latest version.

- `set_description(project_id, text)` appends a new version only if the text changed.
  `update_project(..., description=...)` uses the same rule, so no edit is lost.
- `spec_diff(project_id, since_v)` returns a unified diff (`difflib`) from version
  `since_v` to the latest text, labelled `description v<since_v>` /
  `description v<latest>`.
- When a new version appears, agents are shown `spec_diff(last_seen_v)` before
  starting new work. Planners use the diff to decide which requirements to add or
  retire; builders and guards read the diff to see what changed since their task
  was created.

## 2. Requirements

`project["requirements"]` maps a **stable** id to:

```json
"R1": {
  "id": "R1",
  "text": "The CLI prints a usage line on --help",
  "source": "The CLI must print a usage line on --help",
  "since_v": 1,
  "state": "active",
  "check": {"name": "help-flag", "command": "python3 -m app --help"}
}
```

- The Planner turns the description into numbered requirements `R1, R2, ...` using a
  per-project counter (`req_seq`). Ids are **never reused**, even after retirement.
- `source` is the exact excerpt of description text the requirement came from, so
  any requirement can be traced back to the user's words.
- `add_requirement`, `update_requirement`, `retire_requirement` maintain the map.
- When the description changes, the Planner reads `spec_diff` and:
  - adds requirements for new text,
  - updates the text/source of changed requirements,
  - marks `retired` the requirements whose `source` text was removed.
- **Retirement is not permission to delete code.** A retired requirement's code,
  tests, or laws may only be removed by an explicit task with `kind="remove"`
  that names the retired `Rk`. The Guard checks every deletion against that rule.

## 3. Premade roles and desks (template `"goals"`)

`create_project(..., template="goals")` creates four roles (each with a `special`
field), two desks, and one empty seat per role. `template=None` keeps the old
behaviour unchanged.

| `special` | Role | Permissions | Why it exists |
| --- | --- | --- | --- |
| `planner` | Planner | `read`, `assign` | Turns the description into requirements and tasks; cannot edit code, so it cannot quietly change the spec it is translating. |
| `check_writer` | Check writer | `read`, `write`, `run` | Writes one check per requirement (`project["tests"]`, or Bend `api.bend`/`LAWS.bend`). Needs `write`/`run` to author checks, but sits away from builders so it cannot tune checks to fit the implementation. |
| `builder` | Builder | `read`, `write`, `run`, `web` | Implements tasks to satisfy requirements and their checks. |
| `guard` | Guard | `read`, `run` | Reviews every finished task against the spec: no active requirement check may stop passing, and every deleted file/function/test must belong to a retired requirement or be replaced. Cannot write code. |

Desks decide who can talk (`can_talk` is true only for desk-mates):

- **Spec desk**: Planner + Check writer. They share the spec and can discuss what
  a check should demand, without ever seeing the builder's code or messages.
- **Build desk**: Builder + Guard. They can exchange findings about the code; they
  cannot talk to the Check writer, so checks and Bend laws cannot be negotiated
  down to match whatever the builder wrote.
- The Planner has `assign`, so it can create tasks for any role in the project,
  including the Check writer and the Guard, without needing to talk to them.

## 4. Tasks, dependencies, and review

`create_task` accepts `depends`, `requirement`, `kind` (`build`, `check`,
`review`, `plan`, `remove`, `other`), and `reviews`. Dependencies must be tasks
in the same project, and may not form cycles (checked on create and update).
`accept_task` refuses any task whose dependencies are not all `done`.

Typical order for requirement `Rk`:

1. Planner creates `Rk` and a **check task** (`kind="check"`) for the Check
   writer, plus a **build task** (`kind="build"`, `requirement="Rk"`,
   `depends=[check_task_id]`) for the Builder. The check exists before the code:
   the builder must satisfy an independent check. Because active requirement
   checks run on *every* `finish_task`, the check task is finished (and reviewed)
   before `Rk`'s check command is registered as active; for Bend projects the
   check task's own gate is `bend LAWS.bend --check-only`, which passes on open
   `?TODO` bodies.
2. Builder accepts the build task, implements it, and calls `finish_task`.
3. If the regression checks pass and the project has a Guard role with at least
   one seat, `finish_task` moves the task to **`"review"`** instead of `"done"`
   and creates a review task (`kind="review"`, `role=guard`, `depends=[]`,
   `"reviews": build_task_id`). Without a guard role, `finish_task` still goes
   straight to `"done"` (old behaviour).
4. Guard accepts the review task and calls
   `review_verdict(agent_id, review_task_id, ok, findings)`:
   - `ok=True` -> the reviewed task becomes `"done"`.
   - `ok=False` -> the reviewed task goes back to `"accepted"` by its builder,
     with `findings` recorded on the task. The builder fixes it and finishes again.

A `"remove Rk"` task (`kind="remove"`, `requirement="Rk"`) depends on `Rk` being
retired in the description; the Guard verifies the deletion matches a retired
requirement.

## 5. No direct talking

The user never sends task instructions to agents. The only user channels are:

1. Editing the project description (`set_description` / `update_project`), which
   creates a new spec version.
2. Answering project questions. An agent with `ask_user` calls
   `ask(project_id, agent_id, text)`, which records a question in the project's
   question list. The user calls `answer(project_id, qid, text)`; the answer is
   appended to the description as a new version:

   ```
   Clarification (Q3): <answer text>
   ```

So even answers become part of the versioned spec, and no decision lives only in
chat history.

## 6. The regression rule

`finish_task` runs the project's tests **and** the check of every active
requirement, by passing the `run` callable a copy of the project whose `tests`
list includes all active `check` commands (named `req:<Rk>:<name>`). If any of
them fails, the task stays accepted. A task can reach `"done"` (directly or via
Guard review) only when:

- the project's tests pass,
- every active requirement's check passes, and
- for Bend projects, `bend PROOF.bend --check-only` passes and the contract
  signature check (`contract_violations`) reports no removed/changed defs or laws.

Removing a feature without retiring its requirement therefore fails the build.

## 7. Fitting the Bend 2 "laws" branch

For Bend projects, the Check writer plays the role of the **law author**: from the
description alone (and its own isolated workspace, never seeing project code), it
writes `api.bend` with `?TODO` bodies and `LAWS.bend`. Glance hands those files
to the Build desk; the Builder gets `LAWS.bend` read-only, fills in `api.bend`,
and writes `PROOF.bend`.

- The existing separation maps directly onto the Spec desk (law author) and Build
  desk (builder): there is no channel from builder back to law author.
- The builder's task depends on the law/check task, reusing `depends`.
- The Bend gates map onto requirement checks: the law task's check is
  `bend LAWS.bend --check-only` (open TODOs are expected), and the build task's
  check is `bend PROOF.bend --check-only` plus `contract_violations`.
- Disputes about a contract go to the user as a project question, answered by a
  description clarification, after which a fresh check writer rewrites the laws.
- As with every task, a check/law task also enters `"review"` when a Guard seat
  exists, so the builder cannot start until the Guard has approved the laws.

## 8. What stays for later / open questions

Not implemented in this data-layer draft:

- Wiring into the agent loop: tools (`accept_task`, `finish_task`, `message`,
  `create_task`, `my_seat`, `ask`), permission-based tool hiding, the dispatcher
  that wakes on-duty agents and moves them to roles with open tasks.
- Automatic Planner that reads `spec_diff` and maintains requirements (today the
  caller supplies `add_requirement` / `update_requirement` / `retire_requirement`).
- Storing a per-agent `last_seen_v` and rendering the diff into prompts.
- Guard helpers for file/function/test deletion attribution (diff of git tree vs.
  retired requirements); the Guard role description states the rule, enforcement
  of deletion attribution still needs tool support.
- Bend workspace copying, read-only grants, and proof/contract gate execution
  from `glance/bendlaws.py` (separate branch).
- Requirement check count / timeout policy when many requirements are active.

Open questions for the user:

1. Who is allowed to edit the description — only the user, or may the Planner
   propose wording that the user accepts?
2. Should a Guard rejection loop be capped (e.g. max 2 rounds) before escalating
   to a project question?
3. Should `retire_requirement` be automatic when the Planner sees source text
   disappear, or require an explicit confirmation in the description?
4. For Bend projects, should every requirement have its own law, or one shared
   `LAWS.bend` with a named law per requirement?
5. Should the user be able to reopen a retired requirement (new id, or restore
   the old one)?
6. Should `kind="check"` tasks be exempt from active requirement checks so a
   check writer can author a failing test (TDD red phase) directly on `Rk`?
7. Should the Guard (who shares the Build desk with the Builder) review law
   tasks from the Spec desk, or should law-task review go straight to done to
   preserve the Bend one-way channel?
