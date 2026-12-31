# Bend laws

[Bend 2](https://bend-lang.org/) checks proofs: `LAWS.bend` states laws about functions, `PROOF.bend`
proves them, and `bend PROOF.bend --check-only` prints ALL PROOFS CHECK only when every law holds.
glance uses it as a gate where one agent writes the laws and a different agent writes the code.

## One way: laws first, then code

1. **Law author** works in its own workspace `$GLANCE_STATE/laws/<task>/` (`bendlaws.workspace`), from the
   task text only. It writes `api.bend` (the contract: signatures with `?TODO` bodies) and `LAWS.bend`
   (`import ./api.bend`, then the laws). Done when `bend LAWS.bend --check-only` reports only open TODOs
   (`bendlaws.author_ok`): the laws are well typed against the stubs.
2. **Handoff** (`bendlaws.handoff`) copies both files into the project. `api.bend` is written only if the
   project has none; a later round never overwrites the builder's code. A handoff that removes or changes
   a law already in the project is refused; adding laws is fine.
3. **Builder** fills in `api.bend`, adds helpers anywhere, and writes `PROOF.bend`. It has `LAWS.bend`
   read-only (`bendlaws.builder_grants`; the deeper grant wins and the sandbox applies it to Bash too).
4. **Gate** (`bendlaws.gate`): `bend PROOF.bend --check-only` must pass, the project's `LAWS.bend` must be
   byte-identical to the law author's copy (`bendlaws.laws_intact`; catches a swapped import or a shadowing
   def, not only changed laws), and the contract's signatures must be unchanged in the real `api.bend`
   (`bendlaws.contract_violations`; headers over several lines count in full), or the task is not done.

Nothing flows from code to laws:

- the law author has no grant on the project: no code, no git, no triggers on code paths;
- it shares no desk with the builder and gets no messages, `give_task`, event log or proof results from it;
- the builder's task opens only after the law author's task is finished;
- an agent that built in a project never writes laws for that project afterwards.

## Disputes and existing code

A builder that thinks a law is wrong raises it with the user only. If the user agrees, they change the
task text and a fresh law author (no memory of the old round) writes the laws again.

For existing code, the contract is still written from the task text; the builder adapts the code to it.
glance never extracts signatures from existing code for the law author.

## Bend facts this relies on (v2.0.41, checked)

- `bend` writes its results to stderr; read stdout and stderr together.
- Laws type-check against `?TODO` stubs: open laws and stubs give `Error: N TODOs found.` (exit 1),
  a bad law gives `Error:` with `Location:` (exit 1).
- The same unchanged `LAWS.bend` is then proven against the real `api.bend`; a wrong implementation fails
  with the expected and observed terms (see `fixtures/bend/` and `tests/test_bendlaws.py`).
- Variables are affine: a proof that uses a law's variable twice needs a helper `def` with a `+x`
  parameter, called from the `def Laws.name(x)` that fills the law.

## Not done yet

- Wiring into the org model (`accept_task`/`finish_task`, desks, task dependencies) once it is merged.
- `--verdict` needs the Lean 4.34.0 kernel (nixpkgs has 4.34.1); not packaged.
- The `bend` package is pinned to the linux-x64 release only.
