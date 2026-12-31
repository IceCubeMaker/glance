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

Typical order for requirement `Rk` (round 2: use
`plan_requirement(project_id, rid)`, which creates both tasks in this order and
wires the dependency automatically):

1. **Check first.** A **check task** (`kind="check"`, `requirement="Rk"`) for the
   Check writer is created first; the **build task** (`kind="build"`,
   `requirement="Rk"`, `depends=[check_task_id]`) for the Builder is created second.
   `accept_task` refuses the build until the check task is `done`, so the strict
   order is enforced by the existing dependency rule. The check exists before the
   code: the builder must satisfy an independent check. A check may fail at first
   (test-first red phase): `Rk`'s check carries `"check_active": False` until the
   build task for `Rk` is `done`, so it is not yet part of the regression suite,
   and a check task is never blocked by its own requirement's check. For Bend
   projects the check task's own gate is `bend LAWS.bend --check-only`, which
   passes on open `?TODO` bodies.
2. Builder accepts the build task, implements it, and calls `finish_task`.
3. If the regression checks pass and the project has a Guard role with at least
   one seat, `finish_task` moves a **build/remove/other task** to **`"review"`**
   instead of `"done"` and creates a review task (`kind="review"`, `role=guard`,
   `depends=[]`, `"reviews": build_task_id`). Without a guard role, `finish_task`
   still goes straight to `"done"` (old behaviour). **Check/law tasks
   (`kind="check"`) skip the Guard entirely**: after their own gate passes they go
   straight to `done` and are listed in `project["new_checks"]` for the user
   (see section 9).
4. Guard accepts the review task and calls
   `review_verdict(agent_id, review_task_id, ok, findings)`:
   - `ok=True` -> the reviewed task becomes `"done"`; if it is the build task for
     `Rk`, `Rk`'s check becomes active (`check_active=True`).
   - `ok=False` -> the reviewed task goes back to `"accepted"` by its builder,
     with `findings` recorded on the task. The builder fixes it and finishes again.
   - After **3 rejections of the same task** it goes to `"blocked"` and a project
     question quoting the Guard's latest findings is opened for the user; the
     user's answer unblocks it to `"open"` for the builder (see section 9).

A `"remove Rk"` task (`kind="remove"`, `requirement="Rk"`, title
`"Remove R<n>: <requirement text>"`) is created automatically when `Rk`'s source
text disappears from the description (section 9.3); the Guard verifies the
deletion matches that retired requirement.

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

- `ask(project_id, agent_id, text, about=None, unblock_task=None)` records
  `about` (a requirement id, e.g. a builder's dispute about `Rk`'s check) and an
  optional `unblock_task` (used by the rejection cap). A dispute about a check
  reaches the Check writer **only** through the description change produced by
  the answer; `context_for(check_writer)` never includes questions.
- Agents cannot edit the description directly. They call
  `suggest_description(project_id, agent_id, text, why)` and the user calls
  `decide_suggestion(project_id, sid, accept)` (no agent id: only the user
  decides). An accepted suggestion is applied through `set_description` as a new
  version; a rejected one is kept as `state="rejected"`.

## 6. The regression rule

`finish_task` runs the project's tests **and** the check of every active
requirement whose `"check_active"` is true, by passing the `run` callable a copy
of the project whose `tests` list includes those check commands (named
`req:<Rk>:<name>`). A requirement's check is inactive (`check_active=False`)
until the build task with `requirement=Rk` reaches `done` (directly or after
Guard approval); it then joins the regression suite for that requirement. A
`kind="check"` task additionally excludes its own requirement's check from the
run, so a check writer can finish a brand-new, initially failing check (the
test-first red phase). If any included check fails, the task stays accepted. A
task can reach `"done"` (directly or via Guard review) only when:

- the project's tests pass,
- every active, activated requirement's check passes (except the finishing check
  task's own requirement), and
- for Bend projects, `bend PROOF.bend --check-only` passes and the contract
  signature check (`contract_violations`) reports no removed/changed defs or laws.

Removing a feature without retiring its requirement therefore fails the build;
removing the requirement's source from the description retires it automatically
and queues the explicit removal task (section 9.3).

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
- Disputes about a contract go to the user as a project question
  (`ask(..., about=rid)`), answered by a description clarification, after which a
  fresh check writer rewrites the laws (the new check task carries `not_by`).
- Check/law tasks do **not** enter Guard review: they have their own gate and go
  straight to `done`, then wait for the user in `project["new_checks"]`. The user
  can send one back with `user_reject_check(project_id, task_id, why)`; the task
  reopens with the reason and the requirement's check is cleared. The Guard keeps
  reviewing the builder's implementation, not the laws, preserving the one-way
  Spec -> Build channel.

## 8. What stays for later

Still not wired in this data layer:

- Wiring into the agent loop: tools (`accept_task`, `finish_task`, `message`,
  `create_task`, `my_seat`, `ask`, `suggest_description`, `decide_suggestion`,
  `context_for`, `plan_requirement`, `user_reject_check`), permission-based tool
  hiding, the dispatcher that wakes on-duty agents and moves them to roles with
  open tasks.
- Automatic Planner that reads `spec_diff` and adds/updates requirements.
  Retirement on source removal is already automatic inside `set_description`
  (section 9.3), but adding and updating still goes through
  `add_requirement` / `update_requirement`.
- Storing a per-agent `last_seen_v` and rendering the diff into prompts.
- Guard helpers for file/function/test deletion attribution (diff of git tree vs.
  retired requirements). Every removal is now backed by a `kind="remove"` task
  naming the retired `Rk`, and the Guard role states the rule, but automatic
  attribution of a specific deleted file/function still needs tool support.
- Bend workspace copying, read-only grants, and proof/contract gate execution
  from `glance/bendlaws.py` (separate branch).
- Requirement check count / timeout policy when many requirements are active.
- Reopening a retired requirement: ids are never reused; if the need returns it
  is added as a new requirement and `req_seq` keeps advancing.

## 9. Decisions (round 2)

The round-1 open questions were answered. The data layer now implements the
following; each rule has tests in `tests/test_org_goals.py` that fail when the
rule is broken.

### 9.1 Description edits are suggested by agents, decided by the user (Q1)

Agents never edit the description directly.

- `suggest_description(project_id, agent_id, text, why)` appends to
  `project["suggestions"]` and returns
  `{id, agent, text, why, ts, state}` with `state="pending"`.
- `decide_suggestion(project_id, sid, accept)` is the user's action — it takes no
  `agent_id`. `accept=True` marks the suggestion `accepted` and applies its text
  through `set_description`, which appends a new spec version; `accept=False`
  keeps it as `rejected`. Deciding an already-decided suggestion raises.

### 9.2 Guard rejection cap (Q2)

Each task carries `rejections`. Every `review_verdict(..., ok=False)` increments
it. On the **third** rejection of the same task:

- the task moves to `"blocked"` (instead of back to `"accepted"`);
- a project question is created with `ask(...)` whose text quotes the Guard's
  latest findings and which carries `unblock_task=<task id>`.

When the user calls `answer(...)`, the clarification is appended to the
description as usual and the linked blocked task returns to `"open"` with no
agent, so the builder role can take it again; the per-round rejection counter
resets for the new round.

### 9.3 Removal from the description is automatic (Q3)

Anything removed from the description must leave the program. Whenever the
description changes (`set_description`, `update_project(description=...)`, or an
`answer` clarification — all share one apply helper), the layer computes, for
every **active** requirement with non-empty `source`, whether that exact source
text still appears as a substring of the new text. If it does not:

- the requirement is retired automatically (`state="retired"`);
- one task is created with `kind="remove"`, `requirement=rid`, and title
  `"Remove R<n>: <requirement text>"` (e.g. `Remove R1: Print usage`).

The remove task's role is the project's builder special role when the project
has one; otherwise any role seated in the project; a project with no roles still
gets the task record (unassigned). Re-running the same description change does
not duplicate the task because the requirement is no longer active. The Guard's
rule is unchanged: code/tests/laws may only be deleted as part of a retired
requirement's remove task.

### 9.4 Test-first checks and activation (Q6)

A check task may produce a check that fails at first (the TDD red phase).

- A requirement is created with `"check_active": False`.
- It becomes `True` when the **build** task with `requirement=rid` reaches
  `done` — directly in `finish_task`, or after a Guard `ok=True` verdict.
- `_active_requirement_checks` only includes active requirements with
  `check_active` true, so a new check is not a regression gate before its build
  exists.
- A `kind="check"` task never runs its own requirement's check (the `rid` is
  excluded from its run), even if that check is already active from an earlier
  round.

### 9.5 Check/law tasks skip the Guard; the user reviews them (Q7)

- `finish_task` sends `kind="check"` tasks straight to `"done"` after their own
  gate passes — no Guard review task is created (the Guard still reviews
  build/remove/other work).
- Finished check task ids are appended to `project["new_checks"]` for the user.
- `user_reject_check(project_id, task_id, why)` reopens the check task
  (`state="open"`, agent cleared) with the reason recorded
  (`reject_reason` and `findings`), removes it from `new_checks`, and clears the
  requirement's check (`check=None`, `check_active=False`). Only `kind="check"`
  tasks can be rejected this way.

### 9.6 Separation rules from the Bend design

**a. Isolated check-writer context.** `context_for(agent_id)` returns exactly
what an agent may see. For a seated `check_writer` it returns only
`{description, versions, requirements, task}` — the spec text/history, the
requirements map, and its own current check task (accepted task, else the oldest
open task for its role). It never contains project questions (builder-side
dispute text), Guard findings, Build-desk messages, or build/review/remove
tasks. Other roles receive the broader project/task/question/desk-message
context.

**b. Strict order.** `plan_requirement(project_id, rid)` creates the check task
first and the build task second, with the build task's
`depends=[check_task_id]`. `accept_task` already refuses a task whose
dependencies are not all `done`, so the build for `Rk` cannot be accepted until
the check for `Rk` is done.

**c. Builders never become the project's check writer.** The project keeps
`project["builders"]` (agent ids). Accepting a `kind="build"` task records the
agent. Afterwards:

- `accept_task` refuses `kind="check"` tasks to those agents;
- `sit()` refuses them the project's `check_writer` seat even if they hold the
  role.

The list lives in project state, not agent memory, so it survives a memory-wiping
seat move and a full state reset/reload.

**d. A changed requirement gets a fresh check writer.** When
`update_requirement` changes a requirement's text, its check is deactivated
again. Check writers are recorded per requirement (`check_writers`, plus task
history). The new check task created by `plan_requirement` carries
`"not_by": [<previous check writers of that requirement>]`, and `accept_task`
refuses agents listed in `not_by`.

**e. Disputes go to the user, not to the check writer.** A builder's dispute
about a check is `ask(project_id, agent_id, text, about=rid)`. It reaches the
check side only when the user answers: the answer is appended to the description
as a new version. `context_for(check_writer)` never includes questions, so the
builder's wording and Guard/build-desk context cannot flow into the laws.

### 9.7 Bend law granularity and retired requirements (Q4, Q5)

- **Q4:** one shared `LAWS.bend` with a named law per requirement (the existing
  Bend 2 design in `docs/bend-laws.md` / the laws branch); the requirement-level
  check names (`req:<Rk>:<name>`) still identify each requirement's gate.
- **Q5:** a retired requirement is not restored in place. Re-adding the same need
  creates a new `R<n>` because ids are never reused.
