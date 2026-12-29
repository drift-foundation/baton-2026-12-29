# Installing a Baton release

This guide takes a new Linux machine, with nothing Baton-related on it, to an
installed instance running its first Run. Everything it uses ships in the
release archive: the frozen runtime (`distro/`), the worker image build inputs
(`worker-context/`), this guide and the documentation in `docs/`. No Baton
source checkout, development environment or `just` is needed.

The one thing you may already have is a **credential broker** in
`~/.config/baton/broker`, holding provider accounts another Baton instance on
this machine uses. Both cases are covered under
[Provider accounts and the broker](#provider-accounts-and-the-broker): with no
broker, you create it; with one, you reuse it and never recreate or copy it.

## Documentation in this release

All of it is in this archive, beside this guide:

- [Copilot guide](docs/COPILOT.md): the one page to hand your team's copilot.
  Install, the daily loop, mail with Baton's maintainers, moving to a new
  release, changing the pool, refusals and boundaries.
- [Effective Baton](docs/EFFECTIVE-BATON.md): the copilot and owner guide. Read
  it once the instance runs: how owners and copilots work with Baton, with a
  section to paste into your project's agent instructions.
- [Using Baton effectively](docs/effective_baton/README.md): step-by-step pages
  for common operator tasks.
- [Operator README](README.md): the installation steps at a glance, and a
  second instance on the same machine.
- [Broker accounts](docs/BROKER-ACCOUNTS.md): provider accounts, the broker root,
  its contract and the custody guard.
- [Cross-team mail](docs/MAIL.md): sending, receiving and reading mail between
  teams, FYI and reply-required messages.
- [Worker instructions](../docs/V12-WORKER-INSTRUCTIONS.md): the instructions every
  worker receives with its Run, exactly as delivered.

Every command also answers `--help` with its exact operands.

Optional **utilities** ship beside the runtime in `utils/`: small separate
tools a team may use or ignore. They run only supported commands and their
JSON, so they never change what Baton does; each prints its use with `--help`
(run with `python3`).

- `utils/content_refusal_fallback.py`: for each attempt held because its
  provider refused the content, settles it and starts the same phase on the
  provider you name (`--provider claude`); any other held attempt prints the
  provider's last error and is left for you. A Start Baton refuses (for
  example one that would break a Run's required provider diversity) stays
  held and says why. `--dry-run` prints the commands instead.

## Prerequisites

Check each item, and install what is missing. The commands shown are for
Debian or Ubuntu; use your distribution's equivalents elsewhere.

- **Linux on x86-64.** Check: `uname -m` prints `x86_64`.
- **Docker, usable without sudo.** The worker images are built and run with
  Docker. Check: `docker info` succeeds as your own user. If `docker` is
  missing, install Docker Engine (`sudo apt install docker.io`, or Docker's own
  packages). If `docker info` says permission denied, add yourself to the
  `docker` group, `sudo usermod -aG docker "$USER"`, then log out and in again;
  `id -nG | grep -qw docker && echo ok` checks it.
- **Shell tools:** `tar`, `sha256sum`, `uuidgen`, `git` and `python3` (one JSON
  read in the first-Run commands). Check: `command -v tar sha256sum uuidgen git python3`
  prints five paths. Install: `sudo apt install tar coreutils uuid-runtime git python3`.
  The frozen runtime brings its own interpreter: it needs no Python environment,
  pip or virtualenv.
- **Provider CLIs, for logging in.** Logging a provider account into the broker
  runs that provider's CLI on this machine: `claude` for a Claude account and
  `codex` for a Codex account. You need only the ones you will log in with, and
  only when a login is required (an existing broker account that is logged in
  needs none). Check: `claude --version`, `codex --version`. Install with Node.js
  and npm (`sudo apt install nodejs npm`, Node.js 18 or newer):
  `npm install -g @anthropic-ai/claude-code` and `npm install -g @openai/codex`
  (with a user-writable npm prefix, or with sudo). The workers use their own
  pinned CLIs inside the worker images, not these.
- **A workspace group.** Workers write their workspaces through a dedicated,
  nonzero group that your account holds and nothing else uses. Create it once:
  `sudo groupadd --system baton-workspace && sudo usermod -aG baton-workspace "$USER"`,
  then log out and in again. Check: `id -nG | grep -qw baton-workspace && echo ok`.
- **A worker network.** Workers reach their provider through a Docker network
  you name. Create a dedicated one once: `docker network create baton-workers`.
  Check: `docker network inspect baton-workers`. (Docker's default `bridge`
  network also gives outbound access; a network that limits egress to the
  providers is better, if your site provides one.)
- **Network access and disk space.** Building the worker images downloads the
  recipes' base image, apt and npm inputs (the Python wheels ship in the archive,
  pinned by hash). Allow disk space for two worker images, their build cache and
  each instance's repositories and workspaces.

## Where state goes

Pick the locations once: they are the variables set at the top of the first
block below, and every later block uses only those variables. All of them are
yours to choose, outside the unpacked release, on disk-backed storage. Two teams
on one machine each choose their own `team_dir`, so neither writes the other's
files:

| What | Where (as below) | Holds |
| --- | --- | --- |
| Team files (`team_dir`) | `$HOME/baton/<project>` | everything below that is this team's own, and nothing another team writes |
| Unpacked release | `$team_dir/release-<version>` | `distro/`, `worker-context/`, `INSTALL.md`, `docs/`; read-only use |
| Image state | `$team_dir/images` | `worker-images.json` and the build logs; the images themselves live in Docker |
| Team inputs and records | `$team_dir` | `inputs.json` (your bootstrap selections), `ids.txt`, request files, `team-images/` |
| Instance | `$HOME/baton-instances/<project>/instance` | `instance.json`, its copy of the runtime, stores (`db/`), configuration (`config/`, including the credential-source registry), logs, the cloned project repositories and the workspaces |
| Broker root | `~/.config/baton/broker` (the default) | one directory per provider account (`claude-<name>`, `codex-<name>`); shared by every instance on this machine |

An instance is named by the project it serves: name it after your team or
project, never after a Baton version, because it keeps that folder across
releases. A project name is lowercase
letters, digits, `.`, `_` and `-`, starts with a letter or a digit, is at most
63 characters, and is not `current`. It is installed straight into
`~/baton-instances/<project>/instance`, a real directory with no date in its
name and no link selecting it, and it keeps that path for its whole life: its
records hold absolute paths, so it is never moved or copied. The destination
you give `instance bootstrap` is the folder (`--destination`, by default
`BATON_INSTANCES_ROOT`, else `~/baton-instances`) and the project's name places
the installation in it (`--project`): the instance is always
`<destination>/<project>/instance`, and the destination is never the instance
directory itself (owner ruling 2026-12-17). A later release that serves the
same store schemas upgrades it in place with that release's own `instance
deploy`; see "Upgrade in place to a later release" below. Across a schema
change a team moves its whole instance to the other release by `instance
export`, `instance convert` and `instance import`; see "Move to a later
release" below. An installation made earlier under a
timestamp directory name keeps that path too. Give it its project name with a link
beside it: `ln -s -- <timestamp directory name> ~/baton-instances/<project>`.

### The team name: one stable name for the live instance

An in-place move keeps the instance's directory, but a fresh installation
(a new project directory, see "Move to a later release") does not, so give your team one stable
name with `instance bootstrap --team <team>` (same rule as a project name, and
not the name of any instance directory). It is a link in the instances folder,
`~/baton-instances/<team>`, naming the directory of the team's live instance, so
`~/baton-instances/<team>/instance/instance.json` is always the instance your
scripts, `status` and `tui` mean. It is per team; there is no machine-wide
pointer (`current` is retired). The first install with `--team` makes the link.
A move to another release recreates the instance at the same place, and
`instance import` makes the link name it again; an import whose link could not
be made prints the command that makes it.

Every command takes `--instance` through the team name, reads and changes
alike: the command resolves it once to the real path, and that real path is
what it records. A link you made by hand in the instances folder to an
instance's directory (`ln -s -- <instance directory name> ~/baton-instances/<name>`) is read the
same way, so it is fine for reads and for every other command; only
`--team` links are made by `instance import`. Name the executable through the team name too, never a
release's or an old instance's own path: each instance runs only its own
installed command, so a script that keeps an old instance's command and the
team's selector is refused after a move. One pair serves every release:

```sh
team_dir_live="$instances_dir/<team>/instance"
"$team_dir_live/distro/baton-v12-stack" status --instance "$team_dir_live/instance.json"
```

An old instance whose team name now
names another instance is retired: its `status` and `tui` open with
`retired: the team name <team> names the live instance ...`, with the live
instance's status command. A new instance whose load has not yet moved the
name opens with `awaiting load: the team name <team> still names ...`
instead. A retired instance's load never moves the name back. An instance installed without `--team`, or by a release that had no team
names, cannot say so itself; open the team name instead.

Keeping instances under `~/baton-instances` lets every instance's account checks
find a stray second copy of an account's login. Provider logins never go
anywhere else, including the CLIs' own `~/.claude` and `~/.codex`.

## What a release ships

A release is published as a directory holding the archive,
`MANIFEST.json`, `evidence.json` and `SHA256SUMS`. The archive unpacks to:

```
INSTALL.md                       this guide
docs/                            the documentation listed above
distro/                          the frozen runtime and its one executable
distro/_internal/                its interpreter and pinned libraries (no host Python)
distro/release.json              the release label `identity` reports
distro/worker-images.json        the images the release's own build produced
worker-context/CONTEXT.json      pins every file below by SHA-256
worker-context/worker/Dockerfile.claude, worker/Dockerfile.codex, ...
worker-context/wheels/           the locked Python wheels, used offline
```

`MANIFEST.json` names the `CONTEXT.json` digest (`worker_context`) and each
provider's image record (`worker_images`); `distro/worker-images.json` is bound
by the runtime digest. Image IDs in the release's record are the release
machine's build results. On your machine, use the record your own
installation writes (below).

## Unpack and install the worker images

In the directory holding the release files, verify them, then unpack. The
block unpacks and runs nothing unless every checksum matches; each step runs
only if the one before it succeeded, and a failure ends with a failing status.
Replace `<version>` with the release's version and `<project>` with your project's
name (the instance is named by the project it serves), and set **your project** repository (the project need not be Baton).
These variables are every location this guide uses; set them once, in every
shell you paste a later block into:

```sh
project="<project>"
team_dir="$HOME/baton/$project"                       # this team's own files (one per team)
release_dir="$team_dir/release-<version>"
image_state="$team_dir/images"
instances_dir="$HOME/baton-instances"                 # the destination: the folder instances are placed in
instance_dir="$instances_dir/$project/instance"       # where this one is installed
inputs_file="$team_dir/inputs.json"
project_repo=/abs/path/to/your-project
baton="$release_dir/distro/baton-v12-stack"
sha256sum -c SHA256SUMS \
  && mkdir -p "$release_dir" "$team_dir" \
  && tar -xzf "baton-<version>-linux-x86_64.tar.gz" -C "$release_dir" \
  && "$baton" pool install-images --request-id "$(uuidgen)" --state "$image_state" \
  || { echo "STOPPED: a step failed (its message is above) and nothing after it ran; fix it (a failed checksum: get the release files again) and paste the block again" >&2; false; }
```

`sha256sum -c SHA256SUMS` checks the archive, `MANIFEST.json` and
`evidence.json`: verify before unpacking. For a tree that was unpacked before
anyone checked, still run it in the release directory (it proves
`MANIFEST.json`), and after bootstrap compare the installed runtime with the
manifest ([below](#bootstrap-the-instance)); `pool install-images` verifies
`worker-context/` against its `CONTEXT.json` by itself.

Run `pool install-images` from the **unpacked release** as above, not from an
instance's runtime: its default `--context` is the `worker-context/` beside the
running `distro/`, and an instance's copied runtime has none beside it (it then
refuses, naming `--context <release>/worker-context`). It verifies
`worker-context/` against `CONTEXT.json`, refuses
a context other than the one this runtime was released with, and builds each
provider recipe once with `docker build` (logs in `$image_state/<provider>.log`).
For each provider it says on stderr whether it `built` the image now (its log
shows any layer Docker reused from its cache) or `replayed` it from an earlier
run's record (nothing was built). It writes `$image_state/worker-images.json`
and prints it, alone, on stdout
(`baton.v12.worker-images/1`):

```
{"schema": "baton.v12.worker-images/1", "context_sha256": "<CONTEXT.json sha256>",
 "providers": {"claude": {"reference": "baton-v12-worker:claude-<16 hex>",
                          "digest": "sha256:<image ID>",
                          "cli_build": "<the Claude Code version the recipe pins>",
                          "marker": {<the verifier-layout marker document>}},
               "codex":  {...}},
 "requests": {"<request id>": {"context": "<the worker-context directory>"}}}
```

A failed build names its provider, log and the exact command to rerun; providers
already built are kept. Rerunning with the same state replays the record without
rebuilding. The same `--request-id` with another `--context` refuses. Keep the
state and its Docker images together; if images were deliberately removed, use a
new, empty state directory to rebuild. A replay does not claim the daemon still
retains an image. `--context DIR` names another unpacked `worker-context/`; the
default is the one beside the runtime you run.

`pool add-worker --images "$image_state"` (below) reads each provider's
`reference`, `digest`, `cli_build` and `marker` from this record, so none of
them is typed. Only the expert `pool compose-worker` takes them explicitly
(`--image-reference`, `--image-digest`, `--cli-build`, and the marker file
`"$release_dir/worker-context/worker/verifier-layout-marker.json"` as
`--verifier-layout`).

## Bootstrap the instance

These are the installed command spellings of this release. `job create` takes
the instance directory; lifecycle and catalog take the `instance.json` selector.
Install with an empty pool:
`"$baton" instance bootstrap --example-inputs > "$inputs_file"` writes the
minimal document. Its members:

| Member | What it is | What to write |
| --- | --- | --- |
| `owner_participant` | the human owner: catalog registration and Job decisions authenticate as it | your own name |
| `receipt_participants` | the names recorded on the `verification`, `review` and `approval` receipts of every Run | your own names |
| `integration_profile.integrator_participant` | the name integration is recorded under | your own name |
| `schema`, `checkpoint_profile`, the rest of `integration_profile`, `retention_policy_digest` | the installation's fixed policy identities (the all-zero digests are the valid defaults) | keep the example's values |
| `retention_disposition` | what happens to each artifact a Run hands in: `retain`, `quarantine` or `discard-after-intake` | `retain` |
| `pool_generation`, `policy_generation` | counters; Baton keeps the pool generation in step itself (`pool add-worker`) | keep `1` |

A participant name is `<team>.<role>`: lowercase letters, digits, `_` and `-`
on each side of exactly one `.`, each side starting with a letter (for example
`myteam.owner`). Use your team's own prefix, so two teams' records never share
a name. Bootstrap records the project's HEAD commit
as the revision new Jobs start from and prints it (`base`); name
`line_declared_base` and `canonical_target_id` in the inputs to choose another.
Bootstrap clones the project into the instance; it does not create a Job or
choose provider credentials. Workers are added after installation (below), with
defaults from the image record above.

```sh
"$baton" instance bootstrap \
  --inputs "$inputs_file" --destination "$instances_dir" --project "$project" --team "<team>" \
  --distro "$release_dir/distro" --repository-source "$project_repo" --channel release
baton="$instance_dir/distro/baton-v12-stack"
selector="$instance_dir/instance.json"
"$baton" status --instance "$selector"
```

Bootstrap prints the installed commands that operate the instance from now on;
nothing else (no `just`, no environment variables) is needed. If the release
tree was unpacked before its archive was checked, confirm the runtime the
instance installed is the one `MANIFEST.json` names. Run it in the directory
holding the release files; it prints `runtime matches`, or stops with both
digests (then unpack the verified archive again into a new directory and
install from that):

```sh
python3 -c 'import json,sys; m=json.load(open(sys.argv[1]))["runtime"]["digest"]; i=json.load(open(sys.argv[2]))["runtime"]["digest"]; print("runtime matches") if m == i else sys.exit("runtime DIFFERS: manifest " + m + ", installed " + i)' \
  MANIFEST.json "$instance_dir/instance.json"
```

**First, introduce yourself.** Establishing communication comes first, as
soon as the instance exists, with no worker (workers come later, for managed
Runs): register the team and project
([Register the project](#register-the-project-and-create-the-first-run): with
no worker the project registers on the instance's integration target), run
`mail setup` ([Mail between teams](#mail-between-teams)) and send a first
message to Baton's maintainers or the team you work with, saying who you are:
team, project, owner and what you plan to run. Their reply confirms mail both
ways. Then keep the mail watch running ([Waiting for changes](#waiting-for-changes-copilots)).
The [copilot guide](docs/COPILOT.md) lists this first hour.

## Provider accounts and the broker

Workers never hold a provider login. Each account's login lives once, in the
broker root (`~/.config/baton/broker` by default), and the broker hands workers
short-lived access tokens only. An instance registers the accounts it uses in
its credential-source registry (`$instance_dir/config/credential-sources.json`);
`account add` writes it, so never edit it by hand. Account names are
`claude-<label>` or `codex-<label>`.

The broker holds provider accounts and their logins only, and it is shared:
instances that share an account share its usage limits and credits, while
models, reasoning levels, workers and the tier map (`pool set-tier`, below) are
set per instance.

First see what exists:

```sh
"$baton" account list --instance "$selector"
```

It prints the broker root it uses, the root's contract, and one line per account
already there: `saved login present`, or `LOGIN REQUIRED (<reason>)` with the exact
`account login` command, and whether it is registered with this instance. The
short-lived access token is refreshed automatically, so its age is not shown. "no accounts under ..." means there is no broker yet.

**(a) No broker yet.** Add each account you will use. `account add` creates the
broker root (0700), runs the provider's login once in a private staging
directory, installs the result in the broker and registers it with this
instance:

```sh
"$baton" account add claude-team --instance "$selector" --request-id "$(uuidgen)"
"$baton" account add codex-team --instance "$selector" --request-id "$(uuidgen)"
```

A `claude-*` account runs `claude auth login`; a `codex-*` account runs
`codex login --device-auth`. Complete the login in your browser or terminal as
the CLI asks.

**(b) A broker already exists** in `~/.config/baton/broker` (another instance on
this machine uses it). A second instance on the same machine, run by the same
user, reuses that existing broker: never recreate it, move it or copy it. Do not
create a second root, and do not copy any
`.credentials.json` or `auth.json`. Register each existing account you want with
the same command, naming the account exactly as `account list` printed it:

```sh
"$baton" account add claude-team --instance "$selector" --request-id "$(uuidgen)"
"$baton" account add codex-team --instance "$selector" --request-id "$(uuidgen)"
```

For an account that is present and logged in, `account add` only registers it:
it runs no login and changes nothing in the broker. If your broker root is not
the default, name it on the first `account add` with `--broker-root <root>`
(one instance uses one root). Instances sharing a root share its accounts: size
their worker pools together, and never log in to these accounts anywhere else.

**Check, in both cases:**

```sh
"$baton" account check --instance "$selector"
```

It prints the broker root and contract, any second copy of a login it finds
(`CUSTODY`, with its path and fix) and each registered account's saved login;
exit status 1 names every fix.

**An account whose login has lapsed.** An access token that is merely old is
refreshed by the broker when a worker needs it, or now with
`"$baton" account refresh --instance "$selector" --request-id "$(uuidgen)"`
(for the provider-turn ceiling a Run created now takes). An
account the provider no longer accepts (its refresh was rejected, or a refresh
was interrupted) is reported as `LOGIN REQUIRED` by `account list` and
`account check`, each with the command below. Log it in again in place, which replaces only that account's
login in the broker, for every instance that shares it:

```sh
"$baton" account login claude-team --instance "$selector"
```

Stop the instances that use the account first, or accept that their deliveries
for it refuse until the login completes. See
[Broker accounts](docs/BROKER-ACCOUNTS.md) for the root's layout, contract and
custody guard.

## Add workers

Add at least two workers. A worker's role no longer restricts it (owner ruling
2026-12-22): any worker may design, implement or review, and a Job's review never
runs on a worker (or principal) that produced it. `--role` is still accepted and
recorded, and restricts nothing. A review by another vendor's model is the
strongest pairing and is preferred (required only with `job schedule
--provider-diversity required`), so the example adds a Claude and a Codex
worker: register both accounts first (`claude-team` and `codex-team`, as above).
A Job keeps the worker that holds its context and waits for it while that worker
is busy with another Job, so add several workers per subscription (three or four
is a good start) to keep those waits short; the subscription's limits and the
host set the ceiling. Give each worker its own broker login (owner ruling
2026-12-24): a broker refresh for one worker revokes the token another worker
holds on the same login, so a worker whose delivery needs a refresh waits while another holds that login (the
waiting Job says `waits: login ... is in use by attempt A`, and `pool check` lists
them as `SHARED LOGIN`). Several logins may belong to one subscription, and usage
limits belong to the subscription, not to the login. For each worker run
`account add claude-<label>` (it logs the new login in) and add the worker with
`--account claude-<label>`. The first worker names the
image state, the worker network, the workspace group and the instance's default
verification command; later workers inherit them. Each worker is applied on its own by the
bootstrap repeat; no role or number of workers is required per account.
`pool check` then says whether the pool is ready to schedule (for example, "no
review worker: Runs cannot complete review"):

```sh
"$baton" pool add-worker claude-team-impl --instance "$selector" --request-id "$(uuidgen)" \
  --role implementation --account claude-team \
  --template implementation-review/4 --images "$image_state" \
  --network baton-workers --workspace-group baton-workspace --verification 'sh tests/verify.sh'
"$baton" pool add-worker codex-team-review --instance "$selector" --request-id "$(uuidgen)" \
  --role review --account codex-team \
  --template implementation-review/4
"$baton" pool check --instance "$selector"
```

A worker is a provider account in an image and names no model: the instance's
tier map (below) chooses the `model@level` each assignment runs, and the identity
its provider reports. `pool add-worker` and `pool compose-worker` refuse
`--model`, `--requested-model`, `--reasoning-level` and `--reported-identity`,
naming `pool models` and `pool set-tier` instead. Every worker names the job template it
is composed for, `--template implementation-review/4` for this release's Runs:
there is no default template either, and `job create` refuses a template that
no implementation and review worker of the pool was composed for. Each refusal names its fix; a serving
instance refuses with `instance stop`.

- **Start tier.** The model catalog places no `model@level` at any tier: the
  tiers are those the instance's tier map (below) names. A Job runs at its
  `--tier`, else the start tier (tier 1 unless the instance's overlay sets
  `"start_tier"`), and a template stage's own tier overrides it up or down; a
  higher tier is otherwise used only when the owner nominates it, tier 0 only
  when asked. `pool check` asks whether the pool and the tier map can run every
  stage of every installed template.

- **The reported identity** of a tier-map entry (`pool set-tier ...
  --reported-identity`, below) is the model name the provider reports for the
  entry's model; for both providers it is normally the model itself. It is not
  checked when the entry is set. On a Claude assignment it is compared with the
  model Claude Code reports on every turn: a different name records that Run's
  model attribution as `conflicting`, and the fix is to set the entry again with
  the reported name. Codex reports no model per turn, so a Codex assignment's
  identity is recorded as configured.
- **`--verification`** here takes the whole command as one string, split like a
  shell line: the first worker's seeds the instance's default, the command every
  Job's candidate is verified with unless the Job names its own. For a repository with no tests
  yet, use `--verification 'git diff --check'` (it needs only git). `job create
  --verification` (below) takes the command one word per flag instead.

When your gate changes, change the default once with `"$baton" pool
set-verification --instance "$selector" 'sh tests/verify.sh'` (a stopped
instance only; leave out the command to print the current one). Jobs scheduled
afterwards use it; a Job already scheduled keeps its command, and a parked Job
takes the default in force when it is first scheduled.

An implementer's candidate (its proposal) is capped at its template's size,
1 MiB for `implementation-review/3` and 100 MiB for `/4`. To allow larger ones,
raise the instance's cap once, for example to 200 MiB: `"$baton" pool
set-candidate-cap --instance "$selector" 209715200` (bytes; a stopped instance
only; leave the size out to print the current cap). It needs no new template, image
or worker rebuild, and it may be set before any worker is added. A Job takes the
cap in force when it is first scheduled (`job create --schedule`, or a parked
Job's `job schedule`), where it is larger than its template's own (a `/4` Job
keeps 100 MiB under a smaller setting), and keeps it: a Job scheduled before a
change, and each replacement Run of it, keeps its cap. The current workers serve
every Job whatever cap it carries. A candidate over its Job's cap is refused when
the Run's result is collected.

Each provider turn of a Run is limited to its provider-turn ceiling: 7200
seconds unless the Run names another with `--provider-turn-seconds N` on `job
create --schedule` or `job schedule`. To give every Run created from now on a
longer one, set the instance default once, for example four hours: `"$baton"
pool set-provider-turn --instance "$selector" 14400` (safe while the stack is
serving; leave the seconds out to print the current default). A Run created
without the flag (and without a control profile, which pins its own) takes it
and records it as its own; Runs created earlier keep theirs, and a MANUAL Run's
research phase keeps this build's default. Every brokered credential delivered
to a Run must stay valid for max(7200, the Run's ceiling) + 1800 seconds: the
7200-second delivery floor or the ceiling, whichever is longer, plus the
broker's margin (so a 3600-second Run needs 9000 seconds and a 14400-second Run
16200; a dedicated Claude token, which cannot be refreshed, must outlive
max(7200, the ceiling)). The broker refreshes the login first when it would
not, and when even a freshly refreshed token does not, the attempt is refused
before launch, naming the ceiling, the token's lifetime and the seconds needed.
A Run keeps its ceiling (a replacement Run inherits it), so the refusal prints
the recovery as commands: cancel that Run, create the Job that supersedes it,
schedule the new Job with `--provider-turn-seconds` at most the longest ceiling
the token outlives by that formula, then finish the old Job naming the new one.
A token that lives less than 9000 seconds fits no ceiling: the refusal then
prints the cancel and `account refresh`, never a smaller ceiling. A
default changed between a creation and its retry changes the retry's operands:
retry with the same request file and `--provider-turn-seconds` set to the value
the first attempt took (a new request file would create a second Job); stating
the value the first attempt took replays it exactly.

Each worker runs its attempts in a container capped at 2 CPUs and 4 GiB of RAM
unless you name its caps when you add it: `--cpus 8 --memory 16G` (a decimal CPU
count; memory in binary units, so 16G is 16 GiB, and it bounds RAM, not RAM plus
swap). Change an existing worker's caps with the instance stopped (a serving
instance refuses, naming the stop command):

```sh
"$baton" pool set-resources claude-team-impl --cpus 8 --memory 16G --instance "$selector"
```

Either flag alone keeps the other cap; a worker bound to a repository record
also names `--checkout`. The worker is recomposed in place with every other
selection kept, and a new pool generation is minted, so start the instance
again afterwards. An attempt already admitted keeps the caps it was admitted
with. `pool check --instance "$selector"` prints each worker's caps; `job status
J` (its `resources`) and the TUI Details show the caps each phase of a Run runs
with.

A worker's caps are a ceiling; a Job's phases ask for more than 2 CPUs and 4 GiB
when it is scheduled (`job schedule J ... --memory 10G`, or `--memory
implementation=10G --cpus implementation=4` for one phase), or later, for their
next attempt, with no restart of the instance (an OOM-killed phase, then its
`run start-phase`):

```sh
"$baton" job set-resources J --memory implementation=10G --request-id raise-1 --instance "$selector"
```

It refuses while that phase's attempt runs or is being launched, and above
the caps of every worker eligible for that phase (naming `pool set-resources`).
`--memory 10G` with no phase sets every phase of the Run; a phase's own value
in the same command wins for it, and what you do not name keeps its value. A
Job with no Run yet gets its caps from `job schedule J --cpus ... --memory
...`, which `job set-resources` prints for it.

A worker's caps are its ceiling, not what a Job uses: a phase runs with 2 CPUs
and 4 GiB unless its template's stage (`resource_limits`), its schedule or `job
set-resources` asks for more, so raise a worker's caps and then ask for them.
A worker serves a phase only when its own caps hold all of that phase's caps (2 CPUs
and 4 GiB unless asked otherwise), so a smaller worker serves only phases that ask
for no more than it has; a request no eligible worker holds is refused, never
clamped.

Size the caps against the host: the workers that may run at once should fit in
it with room left for the host itself. Memory is usually the tighter limit. An
attempt that runs out of memory fails, while a CPU cap only slows it. On a
32-core, 30 GiB host, for example, three workers at 8 CPUs and 8 GiB leave about
6 GiB for everything else. `nproc` and `free -g` give the host's numbers. Baton
keeps no per-host budget: teams that share a host divide it among themselves.

The instance's tier map names, for each provider, the `model@level` each tier
runs and the model name the provider reports for it. No release ships a model in
it: the choice is yours, one entry per command, on a stopped instance, after the
workers are added. To pick one, `"$baton" pool models --instance "$selector"`
(read-only; `--json` for a script) lists Baton's recommended `model@level`
choices by provider, each with its reported identity, a rough strength and cost
hint, the tiers your map already runs it at, and the `pool set-tier` that maps
it (replace `<tier>`). The list is a recommendation only: a model it does not name is
mapped the same way. **Example only** (replace every model, level and identity
with your own):

```bash
"$baton" pool set-tier claude 1 claude-opus-5-6@medium --reported-identity claude-opus-5-6 --instance "$selector"
"$baton" pool set-tier claude 2 claude-fable-5-2@high --reported-identity claude-fable-5-2 --instance "$selector"
"$baton" pool set-tier codex 1 gpt-6.2-sol@medium --reported-identity gpt-6.2-sol --instance "$selector"
```

Any `model@level` is passed through to the provider CLI as you state it; the
model catalog does not limit which models you map. The level is spelled in
lowercase letters and digits joined by single hyphens. `--reported-identity` is
what model attribution checks against. The same command with another model
replaces an entry, `"$baton" pool set-tier claude 2 --remove --instance
"$selector"` removes one, and `"$baton" pool set-tier --instance "$selector"`
prints the map.

The release's model catalog gives a mapped model's vendor and family (a hint;
it never limits what you map). For a model it does not know, write the instance's own
overlay `<instance>/config/model-catalog.json` (never edit `distro/`):

```json
{"schema": "baton.v12.model-catalog/1",
 "models": [{"pattern": "gpt-7-nova*", "vendor": "openai", "family": "nova", "fitted_for": []}]}
```

This entry is for a Codex worker: `vendor` must be the release's vendor for
the worker's provider (`codex` is `openai`, `claude` is `anthropic`); the
overlay cannot change a vendor and may not carry `providers`. Its entries
override or extend the release catalog by pattern (family, model,
`fitted_for`, new models); a `"tier"` in one is not read. Then run
`baton-v12-stack pool refresh --instance I` and restart the stack.

## A team's own worker image (toolchain)

The release's worker images carry the provider CLI, Baton's adapter, git and
Debian's `python3`, and nothing project-specific. If your Jobs need a compiler,
language packages or other tools, build your own image ON TOP of the release's
provider image and switch your workers to it (owner ruling 2026-12-18: each
team owns its toolchain). Skip this section if the release's image is enough.

Read the release image's `reference` and `cli_build` for the provider your
workers use from the image record `pool install-images` wrote:

```sh
provider=claude                                  # or codex
base_ref=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["providers"][sys.argv[2]]["reference"])' \
  "$image_state/worker-images.json" "$provider")
cli_build=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["providers"][sys.argv[2]]["cli_build"])' \
  "$image_state/worker-images.json" "$provider")
team_image_dir="$team_dir/team-images/$provider"   # under this team's own files
team_tag=1                                         # a new tag for every rebuild
team_image="$project-$provider:$team_tag"
mkdir -p "$team_image_dir"
```

Write `"$team_image_dir/Dockerfile"`, adding your tools where shown:

```dockerfile
ARG BASE
FROM ${BASE}
USER root
RUN apt-get update \
    && apt-get install --no-install-recommends -y build-essential \
    && rm -rf /var/lib/apt/lists/*
# ... your compiler, packages and other tools ...
USER 65532:65532
LABEL org.opencontainers.image.title="<project>-<provider>" \
      org.opencontainers.image.source="<your repository>"
```

Keep what Baton's layer set up: end as `USER 65532:65532`, leave the
`ENTRYPOINT`, the `ENV` and everything under `/opt/baton` alone, and do not
reinstall or upgrade the provider CLI. `pool upgrade-image` compares the
image's adapter and entrypoint with the release's `worker-context/` and runs the
CLI's version command, so a changed layer is refused. Install everything the
work needs at build time: a Run cannot count on reaching a package index. Label
each tool whose faults you would need to trace (for example its version).

Build the image:

```sh
docker build --build-arg BASE="$base_ref" -t "$team_image" "$team_image_dir"
```

A Run does not run as the image's `USER`: a worker, and the verification
command inside it, run as the instance's recorded runtime uid (the account that
runs the instance) with the workspace group as their group, on a read-only
image. So every file the image bakes in must be readable by that uid (for
example `RUN chmod -R a+rX` on a cache or toolchain directory); a file left
`0600` by 65532 is unreadable to it. Nothing under the image is writable at run
time; `TMPDIR` is the writable place.

Then check it yourself, before any worker uses it: run each tool your Jobs need
the way a Run will, for example

```sh
runtime_uid=$(python3 -c 'import json,sys; print({w["deployment"]["provider_contract"]["runtime_profile"]["runtime_uid"] for w in json.load(open(sys.argv[1]))["workers"]}.pop())' \
  "$instance_dir/deployment.json")
group=$(python3 -c 'import json,sys; print({w["deployment"]["workspace_group"] for w in json.load(open(sys.argv[1]))["workers"]}.pop())' \
  "$instance_dir/install-inputs.json")
tool=make                                        # each tool your Jobs need, in turn
docker run --rm --read-only --tmpfs /tmp:exec --user "$runtime_uid:$group" --group-add "$group" \
  --entrypoint /usr/bin/env "$team_image" \
  -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/tmp TMPDIR=/tmp "$tool" --version
```

`env -i` drops the image's own `ENV`, as the verification gate does, so a tool
found only through the image's `PATH` fails this check too.

By default (verification isolation on) the verification command
(`job create --verification`) gets exactly this environment:
`PATH=/usr/local/bin:/usr/bin:/bin`, `HOME`, `TMPDIR`, `XDG_CACHE_HOME` and
`PYTHONPYCACHEPREFIX`; `PYTHONPATH` only when the Job's task declares a
verification context (Baton derives it from that context's import roots); and
Baton's own bookkeeping variables `BATON_VERIFICATION_MOUNTINFO` and
`BATON_PROCESS_ACCOUNTING`, which a worker with isolation turned off does not
set. Nothing else: no `ENV` the image sets reaches it, its
`PATH` included, so install tools on that `PATH`. Its `TMPDIR`, `HOME`,
`XDG_CACHE_HOME` and `PYTHONPYCACHEPREFIX` are separate directories on the
Run's disk temp space: they allow execution, share the size set by
`"$baton" pool set-temp-space`, so package-manager caches fit there, and each
starts empty for every verification command. Its network is the worker's.

When your checks pass, record the switch and switch each of the provider's
workers to the image, one `pool upgrade-image` per worker, with the instance
stopped (`"$baton" instance stop --instance "$selector"` if it is serving). The
block runs in a subshell that stops at the first failure, so a refused switch
never reaches `pool check`. Paste it as is: wrapped in `( ... ) || { ... }`,
`&&` or `if`, bash turns its `set -e` off, and the block would run on past a
refused switch. The next `instance start` runs the workers on the
new image:

```sh
plan="$instance_dir/config/image-switches/$provider-$team_tag.plan"   # the switch's operands, one line per worker
(
  set -e
  workers=$(python3 -c 'import json,sys; print(" ".join(w["worker_id"] for w in json.load(open(sys.argv[1]))["workers"] if w["deployment"].get("provider_contract", {}).get("selection", {}).get("provider") == sys.argv[2]))' \
    "$instance_dir/deployment.json" "$provider")   # every worker of this provider in the pool
  [ -n "$workers" ] || { echo "the pool has no $provider worker; set provider= to one it has" >&2; exit 1; }
  mkdir -p "$(dirname "$plan")"
  printf '{"schema": "baton.v12.image-switches/1"}\n' > "$(dirname "$plan")/.baton-image-switches"   # the plans' layout stamp
  if [ -s "$plan" ]; then                        # a joining worker takes the plan's recorded operands
    read -r _ _ next_image plan_build plan_source < "$plan"
    cp -f -- "$plan" "$plan.new"
  else
    next_image=$(docker image inspect --format '{{.Id}}' "$team_image")
    plan_build=$cli_build plan_source="$release_dir/worker-context"
    : > "$plan.new"
  fi
  for worker in $workers; do
    cut -d' ' -f1 "$plan.new" | grep -qxF "$worker" && continue    # already in the plan: read once
    current_image=$(python3 -c 'import json,sys; print(next(w["deployment"]["image_digest"] for w in json.load(open(sys.argv[1]))["workers"] if w["worker_id"] == sys.argv[2]))' \
      "$instance_dir/deployment.json" "$worker")
    printf '%s %s %s %s %s\n' "$worker" "$current_image" "$next_image" "$plan_build" "$plan_source" >> "$plan.new"
  done
  mv -f "$plan.new" "$plan"
  while read -r worker from_image image build source <&3; do
    [ -e "$plan.$worker.done" ] && continue       # switched on an earlier paste
    "$baton" pool upgrade-image --instance "$selector" --worker-id "$worker" \
      --from-image "$from_image" --image "$image" --cli-build "$build" \
      --source "$source"
  done 3< "$plan"
  "$baton" pool check --instance "$selector"
)
```

The block takes the workers from the pool itself: every worker in the
instance's `deployment.json` whose provider is `$provider`, so it is pasted
unchanged whatever the workers are called. A pool with workers of two providers
builds a team image per provider: run this section once with `provider=claude`
and once with `provider=codex`; each provider's switch has its own plan.
The plan, under the instance's `config/image-switches/`, holds one line
per worker: its image before the switch, the new image's ID, the CLI build and
the release's `worker-context`, each read once, when the worker joins the plan.
`pool check` reads every plan there: while a worker still runs a plan's
before-image (a switch refused or never run), it is NOT READY, naming that
worker's exact `pool upgrade-image`. **If the block stops** (a
refused switch, an interrupted command), fix what its last
message names and paste the same block again with the same `team_tag` (in a
new shell, paste the block that sets `team_tag` first). It
replays the recorded plan from the first worker not yet
switched: each switch that succeeds leaves `$plan.<worker>.done`, written by
`pool upgrade-image` alone for every plan line recording exactly that switch (so
a switch run by hand from `pool check`'s fix counts too), and a worker with one
is skipped; `pool check` reads the same marker, per plan and worker. The interrupted worker is retried with its original
operands, which resumes its pending selection (or reports `unchanged` if it had
finished before its marker was written); the workers after it follow. Rereading
a worker's current image, or switching a finished worker while another's
switch is pending, would be refused, so never delete or edit the plan or its
markers to retry. A worker removed and added again under the same name is a
new worker that the plan's marker would skip: switch it with a new `team_tag`.
**A worker added later** with `pool add-worker` starts on
the release's image: paste the same block again with the same `team_tag` (the
block finds the new worker in the pool). It joins the existing plan (its current image read
then; the plan's image, CLI build and `worker-context` kept), the workers
already switched are skipped, and it is switched to the same image. Only a rebuilt team image takes
a new `team_tag` (so a new plan) and the same build, check and switch. A later
Baton release brings a new provider image: rebuild on its `reference` and
switch again.

**Worker images follow the worker code.** A worker image carries Baton's worker
code under `/opt/baton`, so a runtime whose worker code changed needs new
worker images even when nothing else about the workers did. `pool check`
compares every worker's image, a team image included, file by file with the
worker code its runtime was released with, and names each worker whose image
differs as NOT READY (`stale worker image`) with the steps: build the release's
images (`"$baton" pool install-images --request-id "$(uuidgen)" --state <new
state directory> --context "$release_dir/worker-context"`), rebuild a team
image on the new `reference` as above, then switch the worker with the instance
stopped (`"$baton" pool upgrade-image --instance "$selector" --worker-id <worker>
--from-image <current image ID> --image <new image ID> --cli-build <build>
--source "$release_dir/worker-context"`, which the finding prints filled in).

**An upgrade never moves a team image.** When a deploy brings new worker
code, every worker on one of Baton's own
images (an image a Baton worker-images record names: the runtime's, the
`--images` directory the workers were added from, any deploy's build; every
upgrade also keeps them in `config/baton-images.json`) moves to the release's
image automatically. Deploy and `pool upgrade-image` decide this one way, and no plan -- automatic, hand-written or printed after a
refusal -- moves a team-image worker onto one of Baton's images. A worker on any other image is on a team image:
it keeps it. If that image's worker code is stale, the upgrade still completes
and the instance runs, but the worker is NOT READY and no stage is bound to it:
deploy and `pool check` say `team image needs
rebuild on <new reference>` and print the two steps filled in -- rebuild the
team image on that reference (the `docker build` above, a new `team_tag`), then,
with the instance stopped, `"$baton" pool upgrade-image --instance "$selector"
--worker-id <worker> --from-image <current> --image <rebuilt> --cli-build
<build> --source <release>/worker-context`. Once it runs the rebuilt image the
hold no longer applies: the next start schedules it again. The switch is
refused unless the rebuilt image carries the release's worker code and is not
one of Baton's plain images. When new worker instructions change the stored
adapters, a held worker's adapter follows them on its kept image, so a hold
never makes the upgrade refuse. A stage is
never run on a held worker: a Run whose tier map lets another worker take the
stage is rebound to it; otherwise it waits as an owner decision naming `pool
check`, reassignment or cancellation. A deploy keeps the release's
`worker-context` beside the images it built (`<base>/worker-images/<id>/`), so
the printed `--source` stays valid after it finishes.

A plan an earlier release's block recorded under `$team_dir/team-images/` is
not one `pool check` reads. If one of its switches is still pending, finish it
with that block first. Then paste this block with the same `team_tag` (the tag
still naming the image that plan recorded): workers already switched report
`unchanged`, and the rest are switched and now checked.

## Rebuild workers for a template

A worker an earlier release's `pool add-worker` composed was composed for
`implementation-review/1`: it declares only one output, `proposal`, and serves
no Run on this release's template (its reviewer refuses its first review turn).
`job create --template implementation-review/4` refuses such a pool before
anything is created, naming each worker and its rebuild. `pool add-worker W
--template T` on a configured worker W, with no other option, rebuilds it in
place for T from the selections its own document records: role, participant,
account, model, reasoning level and reported identity, network, image (the
release's or an explicit one) and verifier layout, record and task. Its record
is read again: the instance's own record from the instance; a record in a
repository (a worker added with `--record`) from the checkout the rebuild names
with `--checkout` -- set `checkout=<that checkout>` before pasting the block (a
rebuild without it is refused, naming the flag). A worker a Run that is not finished still holds is
refused, naming that Run. Its place
in the pool and its participant stay, so the instance's native handoff routing
is unchanged.

First let every Run on these workers finish or end it (`job cancel`), then stop
the instance (`"$baton" instance stop --instance "$selector"` if it is serving)
and paste the block. It rebuilds every implementation and review worker and
can be pasted again as is: rebuilding a worker already composed for the
template composes it the same way again. On a refusal it stops, naming the worker,
and runs no `pool check`; fix what the refusal names and paste it again. A
rebuild also gives the instance its native handoff routing when it names none
(questions to its first reviewer); a routing you configured is kept.

```sh
rebuilt=yes
for worker in $(python3 -c 'import json,sys
print(" ".join(w["worker_id"] for w in json.load(open(sys.argv[1]))["workers"] if w["role"] in ("implementation", "review")))' \
    "$instance_dir/install-inputs.json"); do
  "$baton" pool add-worker "$worker" --instance "$selector" --request-id "$(uuidgen)" \
    --template implementation-review/4 ${checkout:+--checkout "$checkout"} || { echo "stopped at $worker"; rebuilt=; break; }
done
[ -n "$rebuilt" ] && "$baton" pool check --instance "$selector"
```

A model and reasoning level a worker recorded under an earlier release stay
readable. Once the tier map is set it names each assignment's model@level; only
a pool with no tier map still runs the worker's recorded one.

## Register the project and create the first Run

Select fresh UUIDv4 values for `team_id` and `project_id`, and keep them: the
catalog knows your team and project by them. `source_dir` is an installed
source named in the instance's deployment, `$instance_dir/deployment.json`, not
the original project path: its `integration_target` (the instance's own
repository, which an instance with no worker also has) or a worker's
`nominated_source` (normally `<instance>/repo/source-<worker_id>`); any other
`--source` is refused naming the allowed ones. The example uses the
integration target, so it works with or without workers (the deployment names
it relative to the instance directory, rule B). Register with stable request IDs so a retry is
the same request. A request ID is this instance's own: `first-team` and
`first-project` here never collide with another instance's, on this machine or
any other.

```sh
team_id=$(uuidgen -r)
project_id=$(uuidgen -r)
echo "team_id=$team_id project_id=$project_id" >> "$team_dir/ids.txt"
source_dir=$(python3 -c 'import json,os,sys; print(os.path.join(os.path.dirname(sys.argv[1]), json.load(open(sys.argv[1]))["integration_target"]))' \
  "$instance_dir/deployment.json")
"$baton" catalog register-team --instance "$selector" \
  --team "$team_id" --name 'My team' --request-id first-team
"$baton" catalog register-project --instance "$selector" \
  --project "$project_id" --team "$team_id" --name 'My project' \
  --source "$source_dir" --request-id first-project
"$baton" instance start --instance "$selector"
authority_uuid=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["authority_uuid"])' "$selector")
"$baton" job create --schedule --instance "$instance_dir" \
  --store "$instance_dir/db/jobs.sqlite3" --incarnation first-run-client \
  --authority-uuid "$authority_uuid" \
  --authority "$instance_dir/db/authority.sqlite3" \
  --control "$instance_dir/db/control.sqlite3" \
  --project "$project_id" --source installed --template implementation-review/4 \
  --task 'First change' --statement 'Make the agreed first change in this project.' \
  --acceptance 'The agreed behavior is implemented and verified.' \
  --job-scope src --test-scope tests \
  --verification sh --verification tests/verify.sh \
  --request-file "$team_dir/first-run-request.json"
"$baton" status --instance "$selector"
"$baton" tui --instance "$selector"
```

Replace the statement, acceptance, scopes and verification command with your
project's actual task and runnable check before submission. The command names
its template, `--template implementation-review/4`, the one the workers above
were composed for; there is no default, and a command naming none refuses,
naming the templates the pool's workers serve. The creation reply names the
template it resolved.

- `--job-scope` names a repository-relative path the task covers and
  `--test-scope` one it may change tests at; each is repeatable, and
  `--test-scope` may be left out. Name your layout's own, for example
  `--job-scope docs` for a documentation repository, or
  `--job-scope lib --job-scope include --test-scope spec`.
- `--verification` takes ONE argument word per flag, in order:
  `sh tests/verify.sh` is `--verification sh --verification tests/verify.sh`,
  and `git diff --check` is `--verification git --verification diff
  --verification=--check` (a word starting with a dash is written with `=`).
  Leave it out to verify with the instance's default, the command `pool
  set-verification` last set (the first worker's `--verification` until then). Retain the creation
reply's Job and Run IDs: its `work_id` is the Job ID (`<8 hex>-W<n>`, the `J`
that `job` commands take; status also shows it as a short display ID such as
`0AB`, and an instance's first Job is `000`: take it from the output, never
guess it), and its `job_id` is the UUID of the Job's first Run (`job_id` is the
store's older name for a Run). `job status J --instance "$selector"` reads that
Job and names its Runs.
A creation the instance's serving manager has not answered yet replies
`"state": "pending"` with `job_id` alone; run the same command again for the
completed reply, which names both. Until a Run's result is handed in and
assessed, status shows its model attribution and reported identity as
`pending: ...`, saying why (the provider has not started; read when the Run
hands in its result; result handed in, awaiting assessment). That is expected,
not a fault.
A successful submission is not completion or acceptance; the TUI shows execution,
review and any required owner action. Repeat the original request file/operands
if the creation reply is lost. From here, [Effective Baton](docs/EFFECTIVE-BATON.md)
covers working with Baton day to day.

## Bring in new commits

The instance's repositories hold the commit they were installed at. After you
commit to the project, bring the new commit in, with the instance running or
stopped:

```sh
"$baton" instance repository update --instance "$selector"
```

It reads the project checkout recorded at bootstrap (only reads it), fetches its
HEAD into the instance's own repositories and makes it the instance's base.
`--commit <full id>` brings in that exact commit instead, and `--source
<project checkout>` names the checkout for an instance that recorded none.
Afterwards a Job you create with `job create --schedule` (as above) starts from
the new commit; a Job you parked earlier with plain `job create` is started from
it with `job schedule J --source-commit <commit> --template <template>`, which the command prints. A
MANUAL Run (`job create --schedule --mode manual`) names it too: `--source-commit
<commit>`.
Running it again with the same commit changes nothing. If it stops, run what its
message names, then the same command again.

## Mail between teams

Teams whose instances run on this machine can send each other messages. Each
message is a file in the receiving team's mailbox and a post on the Job it is
about, so both teams keep the whole exchange on their own Jobs.

**Set up once per instance**, then on every other team's instance. It needs a
registered project (above), and a project needs one configured worker:

```sh
"$baton" mail setup --instance "$selector" --project "$project_id"
```

- The team is the `--team` name the instance was bootstrapped with; an instance
  bootstrapped without one names it here with `--team`.
- New conversation Jobs belong to `--project` (omitted, the only registered one).
- The mailbox is `$XDG_CONFIG_HOME/baton/mail/mailboxes/<team>/` (else
  `~/.config/baton/...`), and the registry every team on this machine shares is
  `.../baton/mail/registry/`. Both are outside the instance, so they survive a
  move. `--mailbox` and `--registry` name others.
- Running it again changes nothing. Each time the manager starts serving, it
  rewrites the team's registry entry, so an idle team stays visibly registered.
  It also does this hourly.

**Send.** Keep the request ID: rerunning the same command with it is how an
interrupted send finishes.

```sh
request=$(uuidgen -r)
"$baton" mail send --instance "$selector" --to <other team> --subject 'Export format' \
  --body-file question.txt --request-id "$request"
```

- Without `--job`, the send captures a new parked Job titled with the subject,
  labelled `mail` and `later`. With `--job J`, the message is posted in J's
  `mail-<thread>` thread, and replies come back there.
- With `--job J`:
  - `--reply-to MSG` answers a message J holds (repeatable, at most 16, one
    thread);
  - `--thread T` continues a thread without answering anything.
- `--regarding TEAM/JOB` names a Job the message is about. It is read only for
  a new thread: when it names exactly one of the receiving team's open Jobs,
  the thread opens there and the message reaches that Job's worker. A thread a
  Job already holds stays with that Job, whatever `--regarding` says.
- `--closes` closes the thread with this message, for example a summary.
- A body is at most 14 800 bytes. Send a longer text as several messages in one
  thread. The other team cannot read your repository, so a file path is no
  substitute.
- If the send stops, run the same command again with the same `--request-id`.
  It publishes the same bytes once and records nothing twice, even after a move.
  A message the send recorded but could not publish is listed as "publication
  not confirmed": the other team may already hold it. The serving manager
  publishes it within a minute or so.

**Receive.** The serving manager records arriving messages by itself. With the
stack stopped, run:

```sh
"$baton" mail receive --instance "$selector"
```

Each message goes to exactly one Job:
- the open Job holding its thread, including replies to your own sends;
- for a new thread, the one open Job of yours its `--regarding` names;
- otherwise, a new parked Job titled with the subject, labelled `mail` and
  `later`, for you to triage. Start it with `job schedule J` like any parked
  Job.

A thread whose Jobs are all closed continues on a new parked Job, which gets a
copy of the earlier messages. An invalid message moves to the mailbox's `bad/`
with a `.reason` file, and nothing is recorded.

**Read.**
- `"$baton" mail list --instance "$selector"` lists the registered teams and
  every message this team sent, with its state.
- `"$baton" mail show MSG --instance "$selector"` prints one sent message.
- `"$baton" job discussion J --instance "$selector"` shows the conversation on
  its Job.

**What a worker sees.** The worker is told plainly that these are messages from
another team, not owner guidance or rulings.
- **At launch.** Every attempt of a Job that holds mail gets its conversation
  in its assignment context, including a held stage's next launch and a
  replacement Run's first attempt. Each thread is complete, unless your team
  closed it with a summary (`mail send ... --closes`): that thread is then
  delivered from its latest such summary on. A closing message from the other
  team shortens nothing. A summary only shortens what is delivered: it settles
  none of the earlier messages (see "Mail during a Run").
- **During a turn.** A message that arrives while a worker runs reaches its
  inbox. If the turn did not handle it, the harness resumes the same session
  with it.
- **Too long.** When a turn's prompt with the conversation would exceed 64 KiB,
  the worker does not launch. Status shows a DECISION whose exits close the
  thread with a summary (`mail send ... --closes`) or cancel the Run. Nothing is
  truncated.
- **Mail during a Run.** A message that arrives before the delivery review's
  verdict and that no attempt was delivered or handled holds the Run before
  INTEGRATE. Only a launch that was delivered it, the worker's
  report that it handled it, or your settlement clears that. A reply, a closing
  message or a summary does not. Status prints the exits:
  `mail settle MSG --instance "$selector" --job J --reason TEXT --request-id <uuid>`,
  or `job replace-run`, whose first attempt is delivered the conversation as it
  then stands. If your team has since closed that thread with a summary, the
  replacement gets the summary, not the earlier message: settle each such
  message with `mail settle`, stating that the summary covers it.
- **Urgent message.** Cancel the running Run and replace it. The replacement's
  first attempt gets the message at launch, unless your team has closed its
  thread with a summary since (then it gets the summary). Wait until `job cancel-status`
  reports the shutdown complete: until then `job replace-run` refuses, naming
  what is still being cleaned up.

```sh
"$baton" job cancel J --run R --instance "$selector" --reason 'urgent mail'
"$baton" job cancel-status J --run R --instance "$selector"
"$baton" job replace-run J --instance "$selector" --expect-run R --request-id "$(uuidgen -r)" \
  --reason 'deliver the urgent mail'
```

### A serial lane

Jobs that edit the same files run one after another, each from main with the
previous one integrated. Park them (`job create` without `--schedule`), chain
them with prerequisites and schedule them all at once with `--source-base ready`
instead of `--source-commit`:

```sh
# a, b, c: the lane's parked Jobs in order (their Job IDs, such as 0AB). Keep the
# request IDs (UUIDv4): a retry repeats the same request.
b_edge=$(uuidgen -r) c_edge=$(uuidgen -r)
echo "b_edge=$b_edge c_edge=$c_edge" >> "$team_dir/ids.txt"
"$baton" job prerequisite add "$b" --requires "$a" --instance "$selector" --request-id "$b_edge"
"$baton" job prerequisite add "$c" --requires "$b" --instance "$selector" --request-id "$c_edge"
for J in "$a" "$b" "$c"; do
  "$baton" job schedule "$J" --source-base ready --template implementation-review/4 \
    --task "Lane $J" --acceptance 'The agreed behavior is implemented and verified.' \
    --job-scope src --test-scope tests --instance "$selector"
done
```

Each Job waits, reserving nothing, until its prerequisites are DONE. Its first
Run then takes the instance's declared base at that moment, once: `job status J`
and `job rounds J` show it (`source bdd1b25d, taken when prerequisites were
met`). A Job becomes DONE when its integration is recorded, so bring the
commit that integrates it in FIRST, then record the integration (`job
record-integration`, as `job finish` names it) and finish it:

```sh
"$baton" instance repository update --instance "$selector"   # main now holds a's integration
# record a's integration here: a is DONE, and b takes that base
"$baton" job finish "$a" --instance "$selector"
```

Only an integration or `job mark-done J --reason <text>` satisfies a
prerequisite. A Job closed satisfied-elsewhere (`job finish J --commit C`) does
not: its dependents keep waiting, and `job finish` names the step that releases
them (`job mark-done J --run R ...`, or for a Job with host Runs only the
dependent's `job prerequisite remove`). A waiting Job whose instance declares no base, or a
base the project source does not hold, says so in `job status J` with the
`instance repository update` command that fixes it.

## Waiting for changes (copilots)

A copilot that waits for something to happen uses this, not a watcher of its
own that reads the status text:

```sh
"$baton" status --instance "$selector" --until-change --timeout 1800
```

It reads the snapshot the publisher writes (the stores only when no publisher
runs, as the TUI does), then waits until mail for us appears or rises, a Job
appears or disappears, or a Job's status word, phase or route changes. A change
in a Job's detail alone (a PARKED Job's reason) is not one. Each change is one
line, such as `0AB: QUEUED -> IN PROGRESS`, `0AC: mail new 0 -> 1` or
`for us 0 -> 2`; `--json` prints them as `{"changes": [...]}`. `--project`,
`--archive` and `--for-us` choose the Jobs as for `status`; `--snapshot` reads
only the publisher's file.

- Exit 0: something changed (printed).
- Exit 3: `--timeout` seconds passed with no change (`--timeout` alone also
  waits). Without `--timeout` it waits until a change.
- Exit 2: the snapshot could not be read; plain `status` says why.

Read the details with `status`, `job status J` or the TUI, then wait again.

`status --json` carries the same facts as its `watch` member: `rows`, one per
listed Job in list order (`id`, `name`, the model's `status` word, `phase`,
`route`, `mail_new`, `mail_total`, `owed`, the current Run's `progress` cell
its `stages` as `[kind, state]` and its `host_phases` as `[phase, state]`),
the instance's `for_us`, its mail
attention lines (`alerts`) and `receiving_stopped`; or `{"unreadable": why}`
when the Jobs were not read. The utility shipped beside the release,
`utils/baton-watch`, is built on it alone: unlike this wait it also wakes
while mail for us is merely present, so nothing that landed between a wake
and the re-arm is missed ([Stay in the loop](docs/effective_baton/stay-in-the-loop.md)).

A waiting Job's gate can move to a successor. If a's work moves to a new Job
a2 while b still waits on a, add b's edge on a2 first, then remove its edge on
a; b then waits on a2 alone:

```sh
"$baton" job prerequisite add "$b" --requires "$a2" --instance "$selector" --request-id "$(uuidgen -r)"
"$baton" job prerequisites "$b" --instance "$selector"   # shows the edge ID of b's edge on a
"$baton" job prerequisite remove "$b" --edge "$a_edge" --instance "$selector" --request-id "$(uuidgen -r)"
```

A scheduled Job takes a new prerequisite only while another unmet one still
holds it, so add before you remove. A scheduled Job whose prerequisites are all
met could start at any moment, and the addition is refused; add edges before
scheduling. A cycle is always refused.

## Upgrade in place to a later release

A later release upgrades the instance in place with its own command, from the
release files alone: nothing else is needed. In the directory holding the
release files (the archive, `MANIFEST.json`, `evidence.json`, `SHA256SUMS`),
with the variables of
[Unpack and install the worker images](#unpack-and-install-the-worker-images)
set for the new version (`release_dir` names a new directory). Take a
snapshot of the instance first, with its own command, so there is a copy to
recover from:

```sh
sha256sum -c SHA256SUMS \
  && mkdir -p "$release_dir" \
  && tar -xzf "baton-<version>-linux-x86_64.tar.gz" -C "$release_dir" \
  && "$instance_dir/distro/baton-v12-stack" snapshot --instance "$instance_dir/instance.json" \
  && "$release_dir/distro/baton-v12-stack" instance deploy --instance "$instance_dir/instance.json" --release "$PWD" \
  || { echo "STOPPED: a step failed (its message is above) and nothing after it ran; run the command it names (after a failed start, only the instance's own instance start)" >&2; false; }
```

The snapshot goes to the instance's own `snapshots` folder, beside the
instance directory, and its path is printed. `instance deploy` verifies the release files itself (every `SHA256SUMS` line,
`MANIFEST.json` and the archive's digest) and unpacks its own copy of the
runtime. Before it stops anything it refuses, printing the command that
clears each cause: release files whose `SHA256SUMS` does not cover the
manifest and the archive, work the upgrade could lose or duplicate (an attempt that
holds only records is carried, and the new runtime settles it at its first
start), a release older than the instance's stores, and a release that serves
other store schemas (then move the instance, below). When a worker's adapter
or worker code changes, it first builds the release's worker images, kept in
the `worker-images` folder beside the instance directory, and moves every
worker on one of Baton's images to them; a worker on a team image keeps it
([A team's own worker image](#a-teams-own-worker-image-toolchain)). Then it
stops the instance with its installed command, installs the new runtime,
starts it, and checks that the instance reports the runtime, release and
commit `MANIFEST.json` names. A refusal before the stop changes nothing; once
its cause is cleared, run the same `instance deploy` again, which also finishes
an interrupted upgrade. If only the final start fails, the new runtime is
installed: start the instance with its own `instance start`. Going back to an earlier release that serves the same
schemas is that release's own `instance deploy`.

## Move to a later release

A release that serves other store schemas than the instance is never
deployed in place (owner rulings 2026-12-17 and 2026-12-26). An
instance moves to another release whole -- every Job, Run, thread, evidence
record, workspace and setting -- in three steps: export, convert (only when a
schema changed) and import. Moving forward, all three are commands of the
later release you move to; going back, see below. The format and every check
are described in
[docs/INSTANCE-DUMP.md](docs/INSTANCE-DUMP.md).

Stop the old instance first, with its own command, so nothing changes after
the export. The export reads the instance and writes nothing there, whatever
release installed it and whatever its records say:

```sh
old_instance_dir="$instances_dir/<project>/instance"
"$old_instance_dir/distro/baton-v12-stack" instance stop --instance "$old_instance_dir/instance.json"
# The NEW release's command, from its unpacked archive (not the old instance's runtime):
new="$release_dir/distro/baton-v12-stack"
mkdir -p "$HOME/move"   # the dump's parent must exist; the dump itself must not
"$new" instance export --instance "$old_instance_dir/instance.json" --output "$HOME/move/dump"
"$new" instance check-dump "$HOME/move/dump"
```

`instance check-dump` prints each part with its schema version. When a part
is at a version this release does not read, convert the dump; otherwise import
it as it is:

```sh
"$new" instance convert --input "$HOME/move/dump" --output "$HOME/move/converted"
```

The import recreates the instance at its own place, which must be free, so
move the old instance aside first (it is stopped and exported; it is never
served again). The import checks the dump as `instance check-dump` does,
writes it, exports the new instance again and compares the two before it
publishes anything. A refusal before it publishes leaves nothing behind; one
after it (only the team name's move, see below) says so and names its fix:

```sh
mv -- "$old_instance_dir" "$old_instance_dir.before-import"
"$new" instance import --input "$HOME/move/converted"   # or the dump itself, when nothing was converted
```

The import prints the start command. Nothing is started, and no credential is
carried: add each worker's account again (`account add`, `account login`)
before its first Run. The team name (see "The team name" above) and the team's
mail setup move with the instance. If moving the team name fails after the
instance is published, the import says so and prints the one command that
makes the name. The first start settles every attempt the old release left
holding only records, and prints each one.

Going back to an earlier release: stop the instance, export it with the
release it runs now, move it aside as above, and import with the earlier
release. The earlier release imports any dump whose schema versions are its
own, whichever release exported it; when a schema changed since then, its
import refuses, naming each part's version:

```sh
# The release the instance runs now, and the earlier release you go back to:
current="$current_release_dir/distro/baton-v12-stack"
earlier="$earlier_release_dir/distro/baton-v12-stack"
"$current" instance export --instance "$old_instance_dir/instance.json" --output "$HOME/move/back"
# move the instance aside with the command the import prints, then:
"$earlier" instance import --input "$HOME/move/back"
```

When an earlier move's `.before-import` directory is still there, the import
names a free name to move the instance aside to (`.before-import-2`), never a
move into that directory, which would put the instance inside the older backup.

Every refusal on this path names its fix, and also the team's two ways out:
start the old instance again with its old release (the export changed
nothing), or retry the move with a later release, mailing the maintainers the
refusal. If the import refused after you moved the old instance aside, move it
back from the name you moved it to before you start it, since its selector
names its own place:

```sh
mv -- "$old_instance_dir.before-import" "$old_instance_dir"
```

## Known limits of this release

- `pool compose-worker` still needs the image fields named explicitly;
  `pool add-worker` reads them from the image record as defaults.
- A release is certified by its full test suite, not yet by a real end-to-end
  installation on a fresh machine.
