# Using Baton v12 effectively

The working rules for the owner and the copilot who steer a Baton v12
instance. Workers never need this page: each Run delivers their instructions.
What a copilot does day to day, with its commands, is the
[copilot guide](COPILOT.md); installing is [INSTALL.md](../INSTALL.md); exact
operands are in each command's `--help`. Step-by-step pages:
[effective_baton](effective_baton/README.md).

In the commands, `I` is the instance's `instance.json`, `J` a Job (its short
ID, such as `0AB`, taken from the output of the command that created it), `R` a
Run and `K` a fresh request ID (`uuidgen`).

## The words

- **Job**: one durable backlog item (objective, acceptance, project,
  prerequisites, a display ID such as `0AB`). Lists show each Job once.
- **Run**: one bounded execution of a Job (frozen input, workspace, phases,
  result). A Job may have several Runs; only one acts at a time.
- **Phase**: one step of a Run (design, implementation, review). An
  implementer phase is paired with an independent reviewer phase.
- **Attempt**: one admitted execution of a phase. Retrying an attempt happens
  inside a Run; replacing a Run is a different, explicit act.
- **Instance**: the deployment: its stores, scheduler and workers.

## Standard labels

Every team uses these labels; any further labels stay each team's own. Add
and remove them with `job label` and `job unlabel`; filter with
`job list --label L --without-label L2`.

- **Horizon**: the label saying when a Job should land. Every open Job carries
  exactly one. Its value is yours: a version (`14.14`, `0.41`), a date or
  sprint, or plain words (`soon`, `next-week`); `later` means no ETA. Move a
  Job by adding the new horizon and removing the old one
  ([Plan by horizon](effective_baton/plan-by-horizon.md)).
- **Work type**: every Job carries exactly one. `bug`: wrong today. `feat`:
  works, but should work better. `rsrch`: diagnosis, design or a plan; ships
  nothing. Within a release, bugs go first. A wrong type hides risk (a bug
  filed as `feat` waits behind real features), so the owner makes the call.
- **`hot`**: important. It extends to prerequisites: whoever adds `hot`, or adds
  a prerequisite edge to a `hot` Job, labels every open prerequisite `hot` too,
  directly or through a chain.
- **`decision`**: the Job is stuck on an owner ruling. Remove it once the
  ruling is applied.
- **`accepted`**: the Run's independent review passed, but the change is not
  yet on main. Applies to every Job, worker-run and host-run alike. Not
  `done`: DONE is the status that satisfies prerequisites, and a label must
  not suggest it.
- **`merged`**: the change is on main. Replace `accepted` with `merged` once
  the integration is recorded, and keep the Job visible until its release is
  certified, then archive it
  ([Closing and archiving](#closing-and-archiving)).

So the default view (`status` and the TUI, which hide archived Jobs) shows
the release in flight, and excluding `merged` shows its outstanding work: the
TUI's `L` filter takes `+14\.14 -merged`, each term a regular expression
matched against the whole label. `job list`, like `status`, lists only
Jobs not archived; add `--archive all` so a Job archived with the release
label (one cancelled, say) still appears:

```sh
baton-v12-stack job list --instance I --label 14.14 --without-label merged --archive all
```

## Saying why a Job is not moving

Each reason has its own honest representation; discussion alone moves nothing.

- **Waits on another Job**: a prerequisite edge. Add edges before scheduling;
  to move a scheduled Job's gate from J1 to J2, add the new edge first, then
  remove the old one.
- **Waits on an owner decision**: pending on its Run; `job decisions` names the
  act due. Label it `decision`.
- **Parked** by choice: zero Runs and a reason.
- **Ready and queued**: a capacity question, not a decision.
- **Scheduler draining**: new Runs wait for an explicit resume.

```sh
baton-v12-stack job prerequisite add J --instance I --request-id K --requires J2
baton-v12-stack job prerequisite remove J --instance I --request-id K2 --edge EDGE_OF_J1
```

## Handoffs

- Name the outcome, the evidence and what the recipient must decide; point to
  the one durable place holding the detail instead of retelling it.
- To the owner: the decision asked for, the recommendation and its limits.
- Keep the request IDs you used, so whoever resumes can retry instead of guess.

Example: "The export now preserves the escaped value. The focused regression
covers the reported input and the empty case; log and ledger attached. Review
the parser change. Streaming performance is out of scope."

## Rulings

- **One Run's rule is a thread ruling.** Workers read standing rulings at phase
  start and before handoff; the reviewer sees the same ruling.
  `baton-v12-stack run thread ruling R --instance I --request-id K --body 'Reject malformed input; never repair it.'`
- **A ruling that spans Jobs goes in the team's rulings log**: one append-only
  file in the team's repository, an entry written the moment the owner
  decides, before any work acts on it: date, who decided, the Job, the owner's
  words when short.
- **Append, never edit.** A changed mind is a new dated entry naming what it
  supersedes.
- **Briefs cite the log** instead of restating it; reviews check against the
  same entries. After a restart, recover decisions from the log, not memory.
- A ruling that changes the product's specification goes into the design
  document with the Job that implements it.
- A note informs; it does not change scope. Changing a Job's objective or
  acceptance is a deliberate owner act.

## Review rounds and convergence

- Reviewers own convergence as well as correctness. Count rounds per Job,
  across Runs; a new ruling or a change of tactics does not reset the count.
- **Second bounce on the same class of problem**: change tactics: state the
  general rule, sharpen the feedback (minimal reproduction, exact required
  change), or propose a split.
- **Fourth round and after**: every further bounce goes to the owner with the
  blocking decision and the options.
- **Split a Job that stopped converging** into independently acceptable Jobs,
  with prerequisite edges only where one needs another's result, and one Job
  as the joined consumer. Keep tightly coupled work whole.

## Retrying, replacing, or starting over

Decide at which level it failed:

- **An attempt failed**, the Run is still right: settle the ended attempt,
  then start the phase again.
- **The Run is wrong** (wrong base, dead workspace, lost reviewer) but the
  objective and acceptance are right: replace the Run. The Job keeps its ID
  and history. `--expect-run` makes a second replacement refuse instead of
  creating two successors.
- **The success criteria changed**: a new Job
  ([Redo work](effective_baton/redo-work.md)).

```sh
baton-v12-stack run settle-attempt R --instance I --phase review --attempt A --request-id K
baton-v12-stack run start-phase R --instance I --phase review --request-id K2
baton-v12-stack job replace-run J --instance I --expect-run R --request-id K3 --reason 'base was wrong'
```

## Host work

Work done on the host (a fix by hand, a migration, an integration) is visible
in Baton as a host Run; it dispatches no worker.

- **Before host work**: `job create`, then `job open-host-run` on that Job
  (`--phase fix` also starts its first phase, which the notes below go to).
- **Keep it current**: a note at every step that changes what a reader should
  expect, led by the state (`RUNNING:`, `BLOCKED:`, `ACCEPTED:`); the latest
  note shows in `status` and the TUI.
- **Finish a phase when its work is done** and start one named for any wait
  (`join`), so waiting work reads apart from running work. Label the Job
  `accepted` only once independent review has passed and the change waits
  for main.
- **Finish the Job when done.** A Job cannot close while a host phase is open.

```sh
baton-v12-stack job open-host-run J --instance I --request-id K --statement 'Hand migration of the export table' --phase fix
baton-v12-stack run note-host-phase R --instance I --request-id K --phase fix --body 'RUNNING: round 3, fixing review item 2'
baton-v12-stack run finish-host-phase R --instance I --request-id K --phase fix --outcome success --evidence path/to/accepted.diff --note 'ACCEPTED by review round 3'
baton-v12-stack run start-host-phase R --instance I --request-id K --phase join --statement 'Accepted; waiting for the release join'
```

The Run ID is in `status`, beside each host phase (`fix (host) — <run>/fix`).
A script that drives host work posts its notes and labels itself.

## Verification and evidence

- **State the question before a costly run.** A focused regression answers
  "is the failure fixed"; a broader run answers "did it break anything nearby".
- **Reuse evidence** that still applies to the exact candidate and
  environment; repeat only when bytes changed, a result is incomplete, or an
  independent environment is part of the acceptance.
- **Test evidence names** the exact candidate, the command, collected and
  executed counts (equal, or the gap explained), failures, skips, and the
  retained log and ledger.
- **Never report as success** partial output, missing tests, an unknown status
  or a failed check. Label simulations; never claim live coverage from a
  fixture or fabricate an owner receipt.
- **A changed test is a changed claim**: record why; review asks whether the
  new expectation describes intended behavior.

## Records in the repository

- Baton holds live coordination (Jobs, Runs, threads, receipts); the
  repository holds the reasoning. Only repositories and Baton are durable.
- An optional record per Job: dated append-only observations and decisions, a
  plan (accepted facts, current state, one next milestone), a progress account
  (one entry per author), one file per review named by its UTC time.
- At most one record per Job, linked from its objective; the copilot or owner
  maintains it, workers only read it. A plan never copies the board.

## The owner keeps protected Git

- The protected repository's index, commits, branches, tags and publication
  belong to its owner. Agents prepare a diff and the Git steps as a script,
  verify, and hand over; the owner commits.
- A worker's private execution repository is disposable: Git is free there. A
  container or a mount does not make protected storage private.
- **Tag every release** `v<version>` on the exact commit the package was built
  from. The owner creates and pushes the tag; the copilot prepares the command
  with the full commit ID. Order: bump the version, run the gates, the owner
  commits, the owner tags, then deploy.

## Every refusal names a fix

- Baton's refusals name the exact command or decision that lets the act
  proceed. A refusal with no working exit is a defect: report it with the
  command and its whole output.
- Hold project tooling and reviews to the same rule: a fence without an owner
  exit is a defect, even when the fence is right.
- Never reach around a refusal: no opening the stores, no hand edits. A
  question no command answers is a missing capability to report.

## Retrying without inventing an outcome

- Mutating commands take a request ID (`--request-id`). The same ID with the
  same operands returns the original receipt; with different operands it
  refuses as a conflict.
- After a dropped connection, retry with the same ID; never guess whether it
  committed.

## Maintenance: drain, then resume

Draining makes a clean boundary on a busy instance: dispatched Runs reach
their safe boundaries while new Runs wait, until an explicit resume.

```sh
baton-v12-stack scheduler drain --instance I --request-id K --reason 'upgrade'
baton-v12-stack scheduler drain-status --instance I
baton-v12-stack scheduler resume --instance I --epoch E --request-id K2  # E: the epoch drain-status reports
```

A Run that cannot reach a boundary stays visible as a blocker; never treat it
as finished because a worker looks unhealthy.

## Closing and archiving

- Closing records the outcome (DONE, SATISFIED, CANCELLED, REJECTED,
  UNSATISFIED). A later contradiction is a new Job linking the old one.
- Archiving only hides a closed Job and its ended Runs; restoring brings it
  back unchanged. No close archives: archive is always the deliberate, separate
  `job archive J` (for example when a release is certified).
- A finished mail conversation with no Run closes in one step:
  `baton-v12-stack job finish J --instance I --message 'Answered; nothing to do' --request-id K`.
- After an integration, record it first
  ([Finish and archive](effective_baton/finish-and-archive.md)). Recording it
  (or `job finish`) closes the Job, which stays visible; label it `merged` so
  it stays visible with its release, then archive it once the release is
  certified:

```sh
baton-v12-stack job label J --instance I --request-id K --label merged
baton-v12-stack job unlabel J --instance I --request-id K2 --label accepted
baton-v12-stack job archive J --instance I --request-id K3  # after the release is certified
```

## Adding this to your project

Paste this into your project's agent instructions (the file your agents read
first) and fill in the bracketed parts:

```markdown
## Working with Baton

This project coordinates work through Baton v12. Host agents and the owner
follow Baton's `docs/EFFECTIVE-BATON.md` and `docs/COPILOT.md` (shipped in each
release's `docs/`, beside `INSTALL.md`). Baton workers follow only the
instructions delivered with their Run.

Project rules:
- Git owner: only [name or role] commits, branches, tags and pushes the
  protected repository. Agents prepare diffs and scripts.
- Releases: tag every release v<version> on the exact commit the package was
  built from; the owner creates and pushes the tag, the copilot prepares the
  command with the full commit id. Order: bump version, gates, owner commits,
  owner tags, deploy.
- Host work: before it, `job create` and `job open-host-run`; keep its notes
  current; finish the Job when done.
- Labels: one horizon per open Job ([your versions] or later) and one work
  type (bug, feat, rsrch); hot, decision, accepted, merged as in Baton's
  standard labels. Merged Jobs stay visible (not archived) until their
  release is certified.
- Rulings: one Run's rule is a thread ruling; owner decisions that span Jobs
  are appended, dated, to [path to the rulings file].
- Tests: run [focused test command] while iterating, and
  [broad check command] before handoff. Report collected and executed counts.
- Records: Job records, if used, live under [path].
- Mail: the copilot keeps the mail watch running (re-armed every time it ends
  and after every session restart), answers on the Job a message arrived on,
  and closes finished mail Jobs with `job finish J --message`.
```
