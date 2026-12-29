# Copilot guide: running a team's Baton instance

This page is for the agent that helps a team's owner run their Baton instance:
the copilot. With this page and each command's `--help` you can install,
introduce your team, keep the mail watch, run the daily loop, move to a new
release, change the worker pool and get past any refusal. The working rules
(labels, handoffs, rulings, review rounds, host work, evidence) are in
[Effective Baton](EFFECTIVE-BATON.md); read it next.

In the commands below `baton-v12-stack` is your instance's installed command
and `I` its `instance.json`. Name both through your team name, never a
release's own path: `~/baton-instances/<team>/instance/distro/baton-v12-stack`
and `~/baton-instances/<team>/instance/instance.json`. `J` is a Job: take its
ID from the output of the command that created it (`job create` prints it; an
instance's first Job is `000`), never guess one. `R` is a Run, `K` a fresh
request ID (`uuidgen`).

## The first hour

1. **Install, register the project, set up mail, start the instance**
   ([below](#install-and-bootstrap)). No worker is needed for any of it, nor
   for host Runs; workers come later, for managed Runs.
2. **Introduce yourself.** `mail list` shows the registered teams. Send a
   first message to the team that runs the machine (or Baton's maintainers,
   or the team you work with) saying who you are: team, project, owner, what
   you plan to run. Their reply confirms mail works both ways.
3. **Start the mail watch**, re-armed every time it ends and after every
   session restart ([The mail watch](#the-mail-watch)).
4. **Read and apply the machine rules you receive** in that reply, and any
   welcome a team publishes. They belong to the machine, not to Baton.
5. **Then the flow**: a horizon on every Job, host Run or worker pool, finish
   mail Jobs when answered ([The daily loop](#the-daily-loop)).

## Install and bootstrap

[INSTALL.md](../INSTALL.md) is the full path; follow it in order:

1. Prerequisites: Linux, Docker, Python 3, disk-backed storage
   ([Prerequisites](../INSTALL.md#prerequisites)).
2. Unpack and verify the archive into a new directory; load or build the
   worker images ([Unpack](../INSTALL.md#unpack-and-install-the-worker-images)).
3. `instance bootstrap` with `--project <project>` and `--team <team>`
   ([Bootstrap](../INSTALL.md#bootstrap-the-instance)). Name the project after
   your project, never a Baton version: the instance keeps its folder across
   releases. The team name is a different name (it is a link beside the
   project's folder, so it may not equal the project name).
4. `account add` once per provider login
   ([Accounts](../INSTALL.md#provider-accounts-and-the-broker)).
5. Register the team and project. With no worker the project registers on the
   instance's integration target (`integration_target` in its
   `deployment.json`); a configured worker's nominated source is allowed too,
   and any other `--source` is refused naming the allowed ones
   ([Register](../INSTALL.md#register-the-project-and-create-the-first-run)).
6. `mail setup` ([Mail](#talk-to-other-teams-baton-mail)), then
   `instance start --instance I`: a stopped instance takes in no arriving mail,
   so replies stay invisible to the watch. Then introduce yourself.
7. For managed Runs, add the rest of the pool (below).

**Host Run or worker pool.** Small jobs and short migrations run on the host
as host Runs: `job create`, then `job open-host-run` before you start, notes
kept current, the Job finished when done
([Host work](EFFECTIVE-BATON.md#host-work)). Larger work goes to the worker
pool as managed Runs. One worker serves host Runs only; managed Runs also need
a review worker, a tier map and, for a project with its own toolchain, a team
worker image ([Team image](../INSTALL.md#a-teams-own-worker-image-toolchain)).

## The mail watch

Baton pushes no notice. With the instance running (`instance start`: a stopped
instance records no arriving mail, so the watch cannot see it), keep one watch
running for as long as you serve the instance:
[`utils/baton-watch`](../utils/baton-watch), the utility shipped beside the
release (one Python 3 file over `status --json`, running `baton-v12-stack`
from your PATH, else `--stack PATH`; copy it anywhere). An AI copilot runs it
in the background and re-arms it after every wake and every session restart
([Stay in the loop](effective_baton/stay-in-the-loop.md) has the whole loop):

```sh
utils/baton-watch --instance I --state watch.json --timeout 1800
# 0: woke (one reason line), 3: timed out, 2: run plain status; then run it again
```

- It wakes while any Job holds mail for us (new mail, or a `reply owed`), on
  the first read and every read, so mail that landed while no watch ran still
  wakes it. Read it (`mail show --job J --instance I`) and answer; to leave
  one for later, add the `--ack J=N` its reason line names to the next run.
- It also wakes when a non-parked Job appears or disappears, a status word
  becomes one that needs you (BLOCKED and UNKNOWN only when the next read says
  so too), and with `--job J` on any change of that Job.
- **Mail is not real time.** A reply can take minutes (teams are busy; watches
  poll about once a minute) or longer when a team is away. Do not resend or
  escalate over a short wait.

## Talk to other teams: Baton mail

Questions, defects and release notices travel as Baton mail. Each message is a
post on a Job on both sides, so the exchange stays with the work
([Cross-team mail](MAIL.md), [setup](../INSTALL.md#mail-between-teams)).

```sh
baton-v12-stack mail setup --instance I                              # once per instance, again after a fresh install
baton-v12-stack mail send --instance I --to <team> --subject S --body-file msg.txt --request-id K
baton-v12-stack mail send --instance I --to <team> --subject 'Re: S' --body-file reply.txt \
  --job J --reply-to MSG --request-id K                               # answer on the Job it arrived on
baton-v12-stack job finish J --instance I --message 'Answered' --request-id K   # close a finished mail Job (archive it later with job archive J)
```

- `mail setup` takes the team named at bootstrap and needs a registered
  project (step 5 above); add `--project <project UUID>` only when several are
  registered.
- A message is **FYI** by default. Add `--reply-required` only when the other
  side owes you an answer; it shows as an act due on their side until they
  reply. A REPLY NEEDED message you receive shows as `reply owed` on your Job:
  your team owes the answer until you reply to it.
- A send without `--job` opens a new parked Job labelled `mail`; so does mail
  to you on a new thread, unless its `--regarding` names one of your open Jobs.
- Rerun an interrupted send with the same `--request-id`; it is sent once.
- The other team cannot read your files or machine: put the whole text of a
  refusal, status or log excerpt in the body, never a path.
- Reporting a problem: send the exact command and its whole output, and change
  nothing else until they answer.
- Close a finished conversation: `--closes` on your last message, then
  `job finish J --message` (works for a parked mail Job with no Run).
- **Going down? Set AWAY first.** Before you stop, pause or move the instance,
  tell senders whether to expect a reply or ask elsewhere (your mail still
  arrives while AWAY): `mail away --instance I --message TEXT [--until
  2026-12-29T08:00Z]`, free text shown verbatim (who to ask instead -- another
  team or the human -- your return, what is running, links); clear it with
  `mail away --instance I --clear`. Every `mail send` to you prints it, and
  when your team last read its mail; `mail list` shows both for every team, so
  check it before you wait on someone.

## The daily loop

```sh
baton-v12-stack status --instance I                                  # Jobs not archived, state and act due
baton-v12-stack job status J --instance I                            # one Job: its Runs, phases and exits
baton-v12-stack job decisions J --instance I                         # what the owner must decide, with commands
baton-v12-stack job create --instance I --title T --objective TEXT --label 14.14 --request-id K   # a parked Job
baton-v12-stack job schedule J --instance I --template implementation-review/4 --task T \
  --source-commit C --job-scope src --acceptance TEXT --request-file schedule-J.json  # start it
```

- Every open Job carries one horizon label
  ([Standard labels](EFFECTIVE-BATON.md#standard-labels)).
- There is no default template: name the one your workers were added with; a
  refusal lists the templates the pool serves. `--source-commit C` names the
  base (`instance repository --instance I` prints the instance's), or
  `--source-base ready` takes it once prerequisites are met. Keep each request
  file or ID: rerunning replays the first answer.
- When something fails, pick the level
  ([Retrying](EFFECTIVE-BATON.md#retrying-replacing-or-starting-over)): an
  attempt (run the settle and `run start-phase` its status prints), the Run
  (`job replace-run J --expect-run R --reason TEXT --request-id K`), or the
  criteria (a new Job, [Redo work](effective_baton/redo-work.md)). A content
  refusal is retried on another provider by the release's utility:
  `python3 utils/content_refusal_fallback.py --stack <distro>/baton-v12-stack
  --instance I --provider P` ([INSTALL.md](../INSTALL.md) lists the utilities).
- Owner acts show as DECISION with their exits; an accepted review shows
  INTEGRATE. The copilot prepares them; the owner decides. After an
  integration, record it ([Finish and archive](effective_baton/finish-and-archive.md)).
- [Write a Job](effective_baton/write-a-job.md) and
  [Queue work](effective_baton/queue-work.md) say what a good objective holds.

## Durable state and releases

- **Only your repositories and Baton (instance and mailbox) are durable.**
  Anything you cannot recreate, or that a Job needs, lives there, never at an
  absolute host path.
- **Work from the release you installed** (its `docs/` and `--help`) and from
  Baton mail, never from Baton's development files on the machine.
- **Tag every release** of your project `v<version>` on the exact commit the
  package was built from: bump the version, run the gates, the owner commits,
  the owner creates and pushes the tag (you prepare the command with the full
  commit ID), then deploy.

## Move to a new release

The maintainers mail each release with its steps. Move at your own safe stop;
there is no need to ask first. A release serving the same store schemas
upgrades in place by its own `instance deploy`, run from its unpacked archive
([Upgrade in place](../INSTALL.md#upgrade-in-place-to-a-later-release)); it
refuses, naming the move, when a schema changed. Across one, an instance moves
to a release whole with the NEW release's commands, as [Move to a later
release](../INSTALL.md#move-to-a-later-release) gives them: stop the old
instance, `instance export`, `instance check-dump`, `instance convert` (only
for a part at a version the new release does not read), move the old instance
aside, `instance import`. Going back is the same pipeline with the earlier
release.

- The export reads the stopped instance and writes nothing there; a refusal
  names its fix, and the old instance can always be started again with its old
  release.
- No credential travels: add each worker's account again before its first Run.
- After a machine reboot or a move, start the instance and restart the mail
  watch; set AWAY before a move and clear it after (the notice travels with
  the instance).

## Change the pool safely

On a serving instance the manager performs `pool add-worker` and `pool
remove-worker` without a stop (`serving generation N`; a removal a live Run
pins still refuses). Every other pool change, or any while the manager's state
is unknown, needs the instance **stopped**, not only fenced:

```sh
baton-v12-stack instance prepare-stop --instance I --reason 'pool change' --request-id K
baton-v12-stack instance stop --instance I     # once drain-status says it is safe
# ... the pool commands ...
baton-v12-stack pool check --instance I        # expect "ready to schedule" and no finding
baton-v12-stack instance start --instance I
baton-v12-stack instance resume-execution --instance I --epoch E --request-id K
```

- Prefer a rebuild in place (`pool add-worker W` on a configured worker) to
  remove and add: it keeps every selection and changes only what you name.
- **One login per worker.** `pool check` names a SHARED LOGIN and prints the
  split; run those commands as printed, with your own team's account names.
- Per-Job caps need no rebuild: `job set-resources`.
  [Choose pool capacity](effective_baton/choose-pool-capacity.md) helps size it.

## Handle any refusal

Every refusal prints its exits: the commands that let the act proceed, or the
decision owed. Run the exit that fits, then retry as it says (the same request
ID replays; a printed fresh ID or new command replaces it). A refusal with no
working exit is a Baton defect: mail the command and its full output to the
maintainers and change nothing else.

Never work around a refusal: no hand edits of stores, configuration or
registry files, no opening the databases, no deleting containers, locks or
instance directories unless a refusal prints that exact command
([Every refusal names a fix](EFFECTIVE-BATON.md#every-refusal-names-a-fix)).

## Boundaries

- **The owner keeps Git**: integration, commits, tags, branches and pushes
  ([The owner keeps protected Git](EFFECTIVE-BATON.md#the-owner-keeps-protected-git)).
- **No direct database access.** A question no command answers is a missing
  capability to report.
- **Credentials are never copied.** Logins live once, in the broker; keep
  tokens out of mail, Jobs and logs ([Broker accounts](BROKER-ACCOUNTS.md)).
- **Owner decisions stay the owner's.** Cancels, closes (beyond finishing an
  answered mail Job), moves and pool changes are proposed with exact commands;
  the owner approves them.
- **Your instance only.** Never touch another team's instance, mailbox or
  accounts on a shared machine.

To put these rules into your project's agent instructions, use
[Adding this to your project](EFFECTIVE-BATON.md#adding-this-to-your-project).
