# Admission drain operations

Admission, execution stop and worker closure are independent durable controls.
All mutating commands authenticate the installed host owner. Retain each
operation ID and its operands before dispatch; retry the same ID after a lost
reply. These examples describe operator actions, not actions performed by tests.

```sh
baton-v12-stack scheduler drain --instance /instance/instance.json --request-id maintenance-drain --reason maintenance
baton-v12-stack scheduler drain-status --instance /instance/instance.json
baton-v12-stack instance prepare-stop --instance /instance/instance.json --request-id maintenance-stop --reason maintenance
```

A committed drain receipt acknowledges the first-dispatch fence immediately.
New valid submissions still complete and return their durable Job IDs; the
created Jobs stay QUEUED with zero attempts until resume, while already
underway Jobs continue. A prepare-stop
reply with `state: accepted` is only a retained request: the serving manager must
install its stop epoch under instance ownership before stop is acknowledged.
`drain-status` exposes pending stop requests, the committed fence and the separate
safe-to-stop answer. Unknown runtime, dispatch or context evidence blocks safety.
A read-only safety answer is an observation, never reusable shutdown authority.

After observing an open stop epoch, select lossless stop separately:

```sh
baton-v12-stack instance lossless-stop --instance /instance/instance.json --request-id maintenance-lossless --epoch 1
```

This operation revalidates runtime, preparation, context and journal evidence
under instance ownership. Unsafe or changing evidence refuses before any effect.
While the manager serves, an accepted request is answered between sweeps; success
ends its serving loop and releases ownership. Read `lossless_stop_history` and
`lossless_stop_answers` in drain-status for the result. A refused asynchronous
request requires a new operation ID after its blockers are resolved. A successful
receipt binds the epoch, actor, observation time and both store revisions. Exact
replay returns that historical event; later resume or work makes its observation
stale. This command never kills or cancels runtimes.

**Attempts reserved but never started (Job 0H4).** An attempt admitted and
reserved before the stop but never started (waiting for a shared login, say)
blocks lossless stop and would launch at resume-execution. Its refusal names
each such attempt and carries one command that releases them all:

```sh
baton-v12-stack instance release-unstarted --instance /instance/instance.json --request-id maintenance-release
```

Under the open stop epoch (refused otherwise, naming prepare-stop) it records
which attempts it selected under its request id, then settles each through its
own `run settle-attempt` act. An attempt that was admitted is fenced at the
Authority so it can no longer start; a bare reservation whose admission never
happened holds nothing at its runtime owner, and the stop's fence holds every
new admission, so it is released directly (a managed integration's planned
children with it). Either way its custody and allocation are released and its
phase is queued again on the same Run for a new attempt after
resume-execution. Running attempts are never touched. It prints `released`,
`pending` (the serving manager has not answered yet), `refused` (each with its
commands) and `left`. `left` names what it cannot release and why: an
integration operation's attempt (its own settlement, the command shown) and an
offer admitted but never claimed, which no fence can end: the serving manager
settles it once its settle-by instant passes, which releases the allocation
with the phase queued. Anything refused or left makes the command refuse after
printing its answer, ending with the command to run again (a fresh request id
when an attempt was reserved after the recorded selection). The same request id replays its recorded
selection; it never releases an attempt reserved later, and after the epoch
closes it refuses.

**The epoch (Job 0CT).** `--epoch` is optional on `instance lossless-stop`,
`instance resume-execution` and `scheduler resume`: omitted, the command takes
the open stop epoch (the drain epoch for `scheduler resume`), says which on
stderr and prints it in its receipt; a retried request id keeps its recorded
epoch. `status` shows both (`Admission: drained epoch N; execution: stopped
epoch N`). An accepted prepare-stop says the serving manager opens the epoch at
its next pass and carries that `status` command. When no epoch is open yet, or
`--epoch` names another, the refusal says why and carries the commands that
show it, prepare it (lossless-stop) and retry.

**Before a deploy or upgrade (Job 0BN).** A drain alone is not a stop fence:
admitted Runs still reserve workers for their next phases, so draining and
waiting can loop forever. A deploy, `instance upgrade-runtime`, a worker image
or adapter upgrade, or a store conversion refused for unsettled or running work
names this order as exits, filled in for the instance's own command:

1. `instance prepare-stop --request-id <request-id> --reason <reason>`: fences
   every new stage reservation, internal continuations included; running
   attempts are not cancelled. `scheduler drain-status` shows its stop epoch
   (a serving manager may answer prepare-stop only `accepted`).
2. For each running attempt the refusal names (Job, phase, worker): wait for it
   to end, or move it off with `pool lock <worker>`, whose receipt prints its
   `run settle-attempt` when it can be moved (unlock the worker after the
   deploy). A phase whose attempt is held for the owner's decision is never
   waited out: it is named apart, held for the owner's decision with its
   reason, with exactly that hold's owner exits (the commands status and `job
   decisions` show); `upgrade` refuses at once rather than waiting. A held
   attempt that has stopped with its custody unsettled (a provider failure,
   for example a SIGKILL) offers `run settle-attempt`, which keeps its retained
   work: "settle now, start after the move". Any other
   phase that is not settled but not running (quiescent, ended) is named
   apart, to settle, with its `run settle-attempt`. An attempt that holds only
   records (it never started; a prepared room moves with the store) is not
   refused: it is listed "carried, settled by the new runtime at first
   start", and the new runtime's manager
   settles it when it starts, before execution resumes (DESIGN, DEPLOY RULE).
3. The deploy or upgrade again.
4. After it, in the new runtime's spelling: `instance resume-execution --epoch
   <stop epoch>`, and `scheduler resume --epoch <drain epoch>` when a drain is
   open. A resume refused because a dispatch effect has no recorded end names
   each one (action, Job, attempt, phase) with its `run settle-attempt`, then
   the resume again under a fresh request id (the refused one is answered),
   which reconciles each settled effect first. Every blocker `scheduler
   drain-status` lists is named by the deploy or upgrade refusal with its exit,
   whichever runtime is installed.
5. The `run start-phase` of each held phase settled in step 2, on the new
   runtime.

With prepare-stop already open, the refusal says so and names only what still
runs.

`stack stop` remains supervisor control. Its exit status resolves only the
supervisor records it owns, and its runtime-boundary report describes what is
unresolved. It neither creates a stop fence nor produces a lossless receipt.

```sh
baton-v12-stack instance resume-execution --instance /instance/instance.json --request-id maintenance-execute --epoch 1
baton-v12-stack scheduler resume --instance /instance/instance.json --request-id maintenance-admit --epoch 1
baton-v12-stack pool close-worker worker-id --instance /instance/instance.json --request-id worker-close --reason maintenance
baton-v12-stack pool reopen-worker worker-id --instance /instance/instance.json --request-id worker-open
baton-v12-stack pool retire-worker worker-id --instance /instance/instance.json --request-id worker-retire
baton-v12-stack pool lock worker-id --instance /instance/instance.json --reason "provider outage" --request-id worker-lock
baton-v12-stack pool lock --account claude-team --instance /instance/instance.json --reason "weekly limit" --request-id account-lock
baton-v12-stack pool unlock --account claude-team --instance /instance/instance.json --request-id account-unlock
baton-v12-stack pool unlock worker-id --instance /instance/instance.json --request-id worker-unlock
```

A lock (DESIGN SCH-6a, Job 02Y) is for an exhausted subscription or a provider
outage. It stops new admissions to the worker, bound roles included, and leaves
running attempts to finish; the lock receipt names each live stage with the
`run settle-attempt` and `run reassign-worker` commands that move it off.
`--account` locks every worker of this instance that delivers the account,
across all its teams and projects and including workers added later; unlocking
the account keeps a worker's own lock. A Run that only locked workers could
take shows DECISION with the unlock command. Status, `pool check` and the TUI
workers page show LOCKED with the reason, time and owner. Nothing is locked
automatically, and a lock never touches the broker or any credential.

To make an instance wait instead (a shared subscription to conserve, DESIGN
SCH-6b, Job 05U), pause the account for it with
`baton-v12-stack account pause claude-team --instance /instance/instance.json --request-id account-pause`
and end it with
`baton-v12-stack account resume claude-team --instance /instance/instance.json --request-id account-resume`.
Runs that only paused workers could take show WAITING with the resume command,
not DECISION; `drain-status` lists `paused_accounts` and each worker's pauses.
During a drain an underway Run whose worker is paused still shows the pause;
a Run that never dispatched is held by the drain itself.

Execution resume also hands off to the serving owner when its instance guard is
held; an accepted response is not a completed resume. Pending requests and
refusal answers remain visible in drain-status. Unknown dispatch effects are
reconciled only from positive runtime cessation and released resource evidence.

Use observed epochs, not the example number. Neither resume opens the other
fence. Closure prevents first assignments but retains sticky bindings. Retirement
requires reconciled cessation and no outstanding binding; it removes no storage.
Pool activation refuses omitted or incompatible bound workers. Explicit image
mappings must cover each affected stage while preserving worker identity and
immutable allocation profiles; mappings are not context compatibility evidence.

Ordinary creation, document submission and MANUAL creation retain client UUIDs,
explicit registered project selections and exact source pins. Documents retain
their original schemas and member IDs. MANUAL phases require durable selection
and admitted container lineage, not another Job admission permit. Independent
recovery successors retain their existing decision/reservation IDs and require an
explicit project and source pin when the original Job is unbound. On a bound
root, optional operands assert equality. A previously reserved unpermitted
request can receive a write-once association companion; its frozen reservation
is never rewritten. Explicit alternate Work selection is preserved: a new
selected Work commits project-bound with its permit, while a historical unbound
Work remains unbound. Validated review/publication continuations use root lineage.

For a same-instance switch, `drain-status --target-file target.json` evaluates an
explicit target against original Authority, Job and control stores, pool bindings
and retained context profiles. Missing or incompatible evidence blocks readiness.
Cross-instance transfer is not implemented. Context reuse after restart still
requires the context owner's exact generation and profile qualification; a missing
save holds execution instead of silently starting a fresh session.

## Bounded authoring supervisor

New submissions through `tools.authoring_baseline` require an `admission` object
inside the packet's `submission` object. Supply `request_id` (a client-generated
UUIDv4 retained with the packet), `project_uuid`, `source_commit` (exact commit),
`root` (installed instance selector), `route` and `request_file` (an absolute
durable path outside the source tree). The supervisor retains these operands
and the normalized submission in that file before calling the installed owner
intake. It authenticates and checks store/instance correspondence through the
same adapter as the submit command; packet fields do not grant authority.

An admission held by an eligibility hold (for example a serving manager owning
the instance guard) remains queued under that request ID and starts no
supervision. Drain holds no admission: the submission completes with its Job ID
and only first dispatch waits for resume.
Resume the original request through the serving manager; never replace its UUID
or source pin. Packets without `admission` can replay an already admitted
submission but cannot create a new unassociated Job.

## Moving to a later release (no in-place conversion)

This release's formats are Authority 12 and Job store 20 (Job 084L, DESIGN
SCH-1c). It converts no store in place: ordinary store opening never migrates
data, and only the converter of DEP-3a knows an earlier version. An instance
moves whole by export, convert (only when a schema changed) and import, as
INSTALL.md "Move to a later release" shows, each with this release's command:

```sh
/instance/distro/baton-v12-stack instance stop --instance /instance/instance.json
/new-release/distro/baton-v12-stack instance export --instance /instance/instance.json --output /evidence/dump
/new-release/distro/baton-v12-stack instance convert --input /evidence/dump --output /evidence/converted
mv -- /instance /instance.before-import
/new-release/distro/baton-v12-stack instance import --input /evidence/converted
```

`upgrade`, `admin authority-store convert` and `admin run-store convert` on an
instance this release cannot convert refuse before any effect and name the
export, convert and import as their exits. The earlier forward converters (Authority 7-to-9
and 9-to-10, Job store 16-to-17 in
`python/release-records/job-store-conversion-16-17.py`, 17-to-18 and 18-to-19)
are historical: each is run, with its own documentation, by the release that
carried it.

The packet composer accepts these same fields as `compose.admission` in its
owner selections (including installed `next_run` slot selections). It copies
the original identity into the packet and requires `source_commit` to equal
the packet base. It does not derive a project or mint a replacement UUID.
