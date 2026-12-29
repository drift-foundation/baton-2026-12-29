# Provider account checks

An installed instance checks its accounts with
`baton-v12-stack account check --instance <instance.json>` (Job 04S; see
[Broker accounts](BROKER-ACCOUNTS.md)). This page describes the source tool
`v12/python/tools/provider_checks.py`, which checks the **non-interactive Baton
broker credentials** the workers use (Job 043, owner ruling) and keeps the
opt-in live checks of interactive homes. Run it with `just provider-checks
[OPTIONS]` from the repository root or `v12/` (0H8, owner 2026-12-27: the
recipe runs the tool again, with every option passed on, from where you typed
it), or directly as `python3 v12/python/tools/provider_checks.py [OPTIONS]`.
It reads `~/.config/baton/provider-checks.json` unless `--config` or
`PROVIDER_CHECKS_CONFIG` names another file, and checks every discovered broker
source too (each once, whether the configuration names it or not). An interactive home marked `"mode": "live"` (or
under `--live`, one whose entry names no mode) is checked live; everything else,
an entry marked `"mode": "timing"` included, is read from its saved login only,
launching no provider CLI.

## Which broker root (Job 049)

Under `--details` the first lines name the broker root, where it came from, and its
contract ([Broker accounts](BROKER-ACCOUNTS.md#the-broker-root-contract)); a
refused contract and every `CUSTODY` line go to stderr in every report:

```text
broker root: ~/.config/baton/broker (named by ~/baton-instances/<project>/instance/config/credential-sources.json)
broker contract: root 2 (compatible with 1); this release 2
```

Name the instance with `--instance <destination>/<project>/instance/instance.json` (or
`BATON_INSTANCE=...`), or its registry with `--credential-sources PATH` (or
`BATON_CREDENTIAL_SOURCES=...`): the root is then the registry's `broker_root`
(or, for a registry written before 049, the one root its brokered sources share,
labelled `derived`). Without either, it is `$BATON_BROKER_ROOT` or the default,
labelled as such. Every `CUSTODY` line is a second copy of an account's login
found by the guard ([Broker accounts](BROKER-ACCOUNTS.md#one-copy-per-account-the-custody-guard)),
with its path and fix; a refused contract or any `CUSTODY` line exits 1.

```sh
BATON_INSTANCE="$HOME/baton-instances/<project>/instance/instance.json" python3 v12/python/tools/provider_checks.py
```

## Default: broker sources, read-only

The helper always discovers the broker sources under the
broker root above, with or without a configuration file (one `<label>` per source). The provider is inferred
from a `codex-` / `claude-` label prefix, otherwise from the credential file
inside (`auth.json` for Codex, `.credentials.json` for Claude); a source whose
provider cannot be inferred is reported by name and skipped. A hidden
`.login-*` directory is a login's temporary staging, never a source: such
leftovers of interrupted logins are only counted, in one line (`N unfinished
login stagings under <root>`). Interactive homes
(`~/.codex`, `~/.claude`, ...) are never discovered.

A broker source must have exactly one refresher, the credential broker (Job
03B), so **no CLI is ever launched in a broker source** -- not even when a
configuration entry asks for `"mode": "live"`. A broker source is any home under
the broker root, or any home holding the broker's own lock or in-flight marker
(`*.broker-lock`, `*.broker-inflight`), whatever its root. The check prints the
account's long-term [saved login](#saved-login-job-06q); a required login or an
unreadable source counts as a failure. Credential contents are never printed.

### The report: one table per provider (0JD, owner 2026-12-28)

By default the report is one table per provider, Claude first, then Codex; each
login (broker source or interactive home) is one row. Standard output holds
only the tables, the one-line count of unfinished login stagings (when there are
some) and the summary; every other notice (where the root and the configuration
came from, the broker contract, a skipped directory) is under `--details`, and an
actionable finding (a refused contract, `CUSTODY`) goes to stderr with its fix:

```text
CLAUDE
LOGIN                 ACCOUNT              5-HOUR  WEEKLY  FABLE  RESETS
claude-aggati (home)  someone@example.com  94%     31%     0%     5d 14h 38m
claude-aggati         someone@example.com  94%     31%     0%     5d 14h 38m
claude-main           -                    undetermined

CODEX
LOGIN           ACCOUNT
codex-pushcoin  someone@example.com  expired
codex-spare     other@example.com    refused

4 accounts, 1 failed, checked 2026-12-28 13:40:02 UTC
```

- `ACCOUNT` is the login's email only (an organization name misleads: it is
  not the subscription's owner); `-` when the provider names none.
- `LOGIN` and `ACCOUNT` are the identity columns, always shown. `LOGIN` is the account's label; when an interactive home and a broker login
  carry the same one, the home's row is `<label> (home)`.
- One column per window some login of that table has a percentage for
  (`5-HOUR`, `WEEKLY`, each per-model or per-feature one such as `FABLE`), as
  remaining percentage; `-` where a login lacks that window or its percentage.
  `RESETS` is the weekly window's time left. A column no row fills is hidden,
  `RESETS` included.
- A login whose allowance cannot be read shows one word in place of its numbers:
  `expired` (the saved access token's own expiry has passed; its next use
  refreshes it), `refused` (the provider named the login, then refused its usage
  with HTTP 401: the subscription may have ended), `undetermined` (anything
  else: no answer, a timeout, another refusal, no usable percentage reported, a
  login that needs its fix). A failed live check keeps the allowance it measured.
  Every reason, verdict and fix is under `--details`.
- The summary counts accounts and failed checks (the exit code's failures) and
  says when the report was made; custody and contract findings are said above
  the tables, each with its fix, and also exit 1.

`--details` prints each account's own block instead, naming the credential
SOURCE it read, once per subscription, so a green report cannot be mistaken for
the workers' credentials when it read something else:

```text
no config: discovered 3 broker sources under ~/.config/baton/broker

[claude/claude-drift-3] source ~/.config/baton/broker/claude-drift-3 (broker login, read-only)
  saved login present
  account: someone@example.com | Example Org
  Session: 94% remaining; resets in 3h 12m
  Weekly: 20% remaining; resets in 2d 4h 13m
  Opus: 100% remaining; reset not reported

[claude/claude-main] source ~/.config/baton/broker/claude-main (broker login, read-only)
  LOGIN REQUIRED (refresh refused with invalid_grant); fix: `baton-v12-stack account login claude-main --instance /srv/baton/team-a/instance.json --broker-root /srv/baton/broker`

[codex/codex-pushcoin] source ~/.config/baton/broker/codex-pushcoin (broker login, read-only)
  saved login present
  account: someone@example.com | Personal
  usage: unknown: token refreshing, retry later

3 accounts, 1 failed, checked 2026-12-28 13:40:02 UTC
```

Each account is its own paragraph; Claude accounts come first, then Codex.

### Account and remaining allowance (0J5, owner 2026-12-28)

Every account with a saved login also says which account it is and how much
allowance is left. These are read-only reads of the provider's own endpoints
with the login's CURRENT access token, read inside the helper and sent only in
the request's `Authorization` header: it is never refreshed (the broker owns a
broker source's custody; a refresh would rotate it behind the broker's back),
never printed, never put on a command line or in a child's environment. Redirects
are not followed. Each read has a short timeout (10 s, or `--timeout` if lower).

- Claude: `GET https://api.anthropic.com/api/oauth/profile` (account email and
  organization name) and `GET https://api.anthropic.com/api/oauth/usage`, the
  endpoint the Claude CLI's own usage display reads (`anthropic-beta:
  oauth-2025-04-20`). Every window it reports is shown: five-hour as `Session`,
  seven-day as `Weekly`, and each per-model one, one line each, even a spent one
  (`0% remaining`) or one without a usable percentage (`remaining not
  reported`). Windows are an allow-list (copilot 2026-12-28): `five_hour`,
  `seven_day`, and the answer's `limits` entries of group `weekly` and kind
  `weekly_scoped`, each named after its model's `display_name` (`Fable`; their
  `percent` is the share used); its `weekly_all` entry is the same seven-day
  window, read when `seven_day` is absent, shown once. An incomplete window (no
  utilization or reset) is shown as not reported, never a failure of the report. Every other key or kind (`seven_day_<model>`, a breakdown, spend
  or dollars, any future key) is never a window, whatever it holds. An answer with no per-model window says `per-model:
  not reported`. No dollar, credit or spend field (`extra_usage`, ...) is ever
  read or shown (owner 2026-12-28: the subscriptions are fixed-cost).
- Codex: the account email (else the profile claim's email) and the default
  organization listed in the auth claim (marked default, or the only one
listed) come from the saved id token, as Codex
  reads them (no network); the ChatGPT plan is not an organization, so an id
  token without one says `organization not reported`. Usage comes from `GET
  https://chatgpt.com/backend-api/wham/usage`, where the Codex CLI reads its
  rate limits: the account's windows and each additional (per-feature) limit,
  named after it (`GPT-5.3-Codex-Spark session`).

A configuration never hides a broker login: each broker source it does not name
is checked too, once (`N broker logins shown below are not in the
configuration`). A live-checked Claude home shows the five-hour and seven-day
windows its stream reports (the same allow-list). A usage sample is observed when its answer arrives; a
line that would contain the login's own token is replaced by `unknown`.

An answer that cannot be had is `unknown: <why>`, never a failure of the check
or a change of the exit code: an HTTP 401 is `unknown: token refreshing, retry
later` (the token is mid-refresh) -- except for usage of an account the
provider still names (Claude's profile answered; Codex's id token), which is
`usage: refused by the provider (HTTP 401) -- the subscription may have ended`
with the `account check` command that confirms it; another refusal names its HTTP status; a
timeout, an unreachable provider or an unreadable answer says so. An access token
already expired is not sent (`its next use refreshes it`). A login that needs its
fix prints only that fix.

Under `--details` the report names the configuration used (`config: <path>`)
or says `no config: discovered N broker sources`. With neither a configuration nor a
broker source the helper exits 2 naming both locations.

## Optional configuration and opt-in live checks

A JSON document at `${XDG_CONFIG_HOME:-$HOME/.config}/baton/provider-checks.json`
(or `--config PATH` / `PROVIDER_CHECKS_CONFIG`) names the accounts to check; each
discovered broker source it does not name is checked too, once:

```json
{
  "accounts": [
    {"provider": "codex", "label": "codex-pushcoin", "home": "/home/you/.config/baton/broker/codex-pushcoin"},
    {"provider": "claude", "label": "claude-interactive", "home": "/home/you/.claude", "mode": "live"}
  ]
}
```

`home` is an absolute path (resolved to its real path). Baton never expands `~`
(06I, owner 2026-12-19): a home that holds one is refused, naming your home directory;
omitted homes mean `$HOME/.codex` / `$HOME/.claude` and do not inherit
`CODEX_HOME` or `CLAUDE_CONFIG_DIR`. Do not put credentials in this file.

An entry's `mode` is `timing` or `live`. **Live is opt-in**: an entry runs the
saved-login and one live request only when it says `"mode": "live"`, or when it
names no mode and the helper runs with `--live`. Otherwise its saved login is
read and, when it is present, its current access token is sent to the provider's
read-only account and usage endpoints ([below](#account-and-remaining-allowance-0j5-owner-2026-12-28));
no CLI starts and nothing is refreshed (the mode keeps its historical name `timing`). Live requests can consume usage and refresh the home's token; they never
reach a broker source. A live check of a missing home fails without CLI
execution. The selected home is passed to the provider CLI, which owns
credential lookup; the check does not attest a person's identity.

```sh
python3 v12/python/tools/provider_checks.py                                         # discovered broker sources
python3 v12/python/tools/provider_checks.py --config "$HOME/provider accounts.json"  # explicit configuration
python3 v12/python/tools/provider_checks.py --live --timeout 30
```

Missing (when named explicitly), empty or malformed configuration fails before
any CLI starts, with a setup pointer.

## Results and limits

Example presentation with `--details` (illustrative, not a measured account result):

```text
[claude/claude-default] source ~/.claude (interactive home, live check)
  login: ok; live: ok
  account: someone@example.com | Example Org

[codex/codex-default] source ~/.codex (interactive home, live check)
  login: ok; live: usage-limited
  account: someone@example.com | Personal
  Weekly: 48% remaining; resets in 2d 4h 13m

2 accounts, 1 failed, checked 2026-09-25 13:40:02 UTC
```

A saved login can pass while a live request fails. Both checks run for each
account even after an earlier failure. `usage-limited` distinguishes recognized
quota/rate-limit diagnostics from recognized `authentication-error` or
`not-logged-in`. Recognized local argument/settings/MCP errors are `invocation-error` with a
fixed setup hint. Unknown failures include the CLI exit code and a pointer to
these instructions; ambiguous or
unrecognized successful output is `inconclusive`. These diagnostic categories
are best-effort, not account-level billing or credential validity guarantees.
Raw output, tokens and response text are never printed; the account line (0J5) names the account's email and
organization as the provider reports them.

For `invocation-error`, compare the installed provider's `--help` with the
probe options in `v12/python/tools/provider_checks.py`; check the CLI version before
changing account authentication. The Claude probe explicitly separates its
positional prompt from variadic options with `--`. An unclassified failure is
not evidence of invalid credentials: preserve the account label, check phase,
exit code and CLI version for investigation rather than sharing raw auth output.
After the reviewed correction, the owner's live-confirmation command is
`python3 v12/python/tools/provider_checks.py --live` (or the same optional private config path used before).
No author/reviewer live result is claimed.

Live success requires the CLI's structured successful terminal result and a
nonempty assistant response. It does not depend on model branding or exact
one-word formatting. Codex uses JSON events; Claude uses JSON stream events and its terminal result.
Exit codes: 0 means every login/live check passed, 1 means at least one failed/inconclusive (or a custody/contract finding),
2 means invalid/unavailable configuration or arguments, 130 means interrupted.

Each check has a 45-second wall-time bound by default (maximum configurable
300 seconds) and a 1 MiB combined capture limit. Cleanup terminates its POSIX
process group, allowing up to 0.5 seconds before SIGKILL and waiting for the
leader. Ctrl-C and SIGTERM stop the current check; later accounts are not run
on interruption. This bounds local processes in that group, not remote request
cancellation or descendants that deliberately escape the group.

Requests run in an empty temporary directory. The Codex live probe uses read-only sandboxing,
ephemeral sessions and ignores user execution config/rules; Claude disables
tools, hooks, MCP sources, skills and session persistence for this check.
Neither tests a project's full agent configuration. CLI-managed authentication
may perform its normal refresh or write its own metadata during a human-selected
live request; the helper never invokes login, logout or a refresh command.

Known credential, endpoint and alternate-backend environment overrides are
removed from **child** environments so an inherited API key does not silently
replace a selected saved login; parent environment is unchanged. This task
checks saved-login accounts, not ambient API-key/Bedrock/Vertex/Foundry setups.
Provider CLI/keychain semantics still apply. Timing mode reads the credential file's long-term login and, for the account and usage reads, its current access token (sent only in a request header, never printed or refreshed); live mode leaves credential lookup to the provider CLI and adds the same account read afterwards.

## Saved login (Job 06Q)

A timing-mode account prints one line about its long-term login, never a
token value and never the short-lived access token's timing (it is refreshed
automatically at its next use); its account and usage lines (0J5) follow it. Every surface (this tool, `account list`,
`account check`, `account add` and the broker's `status`) asks the broker's one
lock-aware decision (`broker_accounts.Account.login_state`) and prints its one
fix (`login_fix`):

- `saved login present`: the credential file holds a refresh token (Claude
  `claudeAiOauth.refreshToken`, Codex `tokens.refresh_token`). For an interactive
  Codex home an `OPENAI_API_KEY` alone is also a login; a broker source is not,
  because the broker refreshes ChatGPT tokens and refuses a source without them.
  Whether the provider still accepts a saved refresh token is known only to the
  provider, so nothing more is claimed.
- `LOGIN REQUIRED (<reason>); fix: ...` only when a lapse is established: no
  saved login, no refresh token, an API key only (broker source), a refresh
  refused with `invalid_grant`, or an in-flight marker that outlives the broker
  lock (an interrupted refresh may have spent the refresh token).
- `cannot read saved login: <cause>; ...` when the login cannot be inspected (a
  directory that cannot be searched, a file or broker lock that cannot be opened)
  or its content cannot be parsed. That is never a lapse. Permission denied is
  fixed by the modes (`fix: chmod 700 <dir> && chmod 600 <file>`); any other
  inspection failure names `inspect: ls -la <dir>`; only content that was read and
  cannot be parsed is replaced, by an explicit `--force` login of that one account.

- `PROVIDER MISMATCH (...)` when the check names one provider and the account
  directory's `claude-`/`codex-` prefix the other. No command is printed (the
  other provider's file is not this account's login); correct the entry's
  `provider`. It counts as failed.

No printed fix ever replaces a healthy login. The one step that replaces a
login decides again under the broker lock immediately before writing: unless
forced for that account it replaces only a lapse found then, keeps a login that
became healthy meanwhile, and never replaces a source it cannot read. Each fix is an absolute, quoted
command for exactly this account in exactly the root the decision was made on. A
broker source is logged in through the broker's staged login:
`baton-v12-stack account login <account> --instance <instance.json> --broker-root <root>`
(with `--force` only for unparseable content) when the instance's own registry names this root (`account login` refuses a
`--broker-root` that is not the instance's root), otherwise
`<python> <absolute>/tools/broker_accounts.py --root <root> login <account>` (forced:
`... login <account> --force <account>`).
A forced login replaces only the one account it names. A source whose directory
has no `claude-`/`codex-` prefix is renamed first, so `login` can find it, and
only to a name that is not taken; when that name is an existing account no
command is printed, only why. An interactive home gets the provider's own login with its
config: `CLAUDE_CONFIG_DIR=<home> claude auth login` or
`CODEX_HOME=<home> codex login --device-auth`. Both non-present answers count as
failed. A live check's own `login:` result is its login state; when that says
`not-logged-in` or `authentication-error`, a `fix:` line names the home's login
command.

## Remaining allowance and reset times

Each account groups login/live status with readable session/weekly remaining
percentages and the time left until each reset, in days, hours and minutes
(`resets in 2d 4h 13m`, `resets in 45m`; one formatter for every window of every
account). A live-checked interactive home keeps these live sources below and adds
its account line, read after the CLI ran; every other account reads the
[endpoints above](#account-and-remaining-allowance-0j5-owner-2026-12-28). Only windows with usable remaining
allowance are shown; unavailable windows and reset-only rows are omitted. If no
window is usable, only login/live results appear for that account (its table
row says `undetermined`). The one UTC timestamp at the report end (`checked`)
means local report completion, not simultaneous measurement of the accounts. Raw source
identifiers, window-minute fields and repeated credit notices are omitted. Codex uses its supported
`account/rateLimits/read` interface through one bounded stdio app-server process
in the selected home. It sends initialization and the account read only; it
creates no thread or model turn. The app-server uses its own account/config
semantics; the live probe's ignore-config flags do not apply to this process.

Window duration determines the label: a positive duration below 24 hours is
`session`; 10080 minutes is `weekly`. Primary/secondary positions are not assumed
to mean session/week. Remaining is 100 minus a valid provider percentage. The
`codex` bucket gives the account's own windows; every other bucket returned is an
additional (per-feature) limit, shown by its `limitName` as the usage endpoint's
additional limits are (`<limit> session`, `<limit> weekly`); a name two limits
share is spelled with each one's id (`Shared (feature_a) session`). Missing,
unsupported or ambiguous windows and invalid percentages are unavailable. A reset
at or before sample observation makes remaining unavailable and hides that row.
An absent or invalid reset is independently shown as not reported even when a
percentage is available.
Sample observation remains local check completion time internally for stale
validation; the final report timestamp is not proof of server-data freshness.

Claude collects public `rate_limit_event` fields from its existing live ping
stream; it makes no additional model request. A reported `five_hour` window maps
to session and `seven_day` to weekly. Fractional utilization becomes remaining
percentage. Model-specific limits, overage, token counts, costs and purchased
credits are never converted into aggregate subscription allowance. Credits stay
separate and their balance is not displayed or used.

These events may describe only the currently limiting window. A successful ping
does not guarantee either or both windows. Missing fields remain unavailable;
invalid/stale percentages, conflicting samples and missing/mismatched session
attribution never invent an allowance. Repeated identical samples are accepted.
The terminal result still determines live success, independently of quota data.
For a full human report, enter `/usage` in the selected Claude account. The helper
does not invoke that report, experimental snapshot requests or internal window
fields, and does not scrape terminal output or credentials.

Usage is informational and does not change the aggregate login/live exit code.
A timeout, missing CLI, RPC error or malformed response leaves usage unknown
internally and omits its rows; it is not an authentication verdict. Login/live
failures and their sanitized diagnostics remain visible. Codex runs up to three
bounded subprocesses per account (login, live, usage); Claude runs two. The same
time, output and process-group cleanup bounds apply to the usage query. No raw
RPC response or server diagnostic is printed.

The interfaces are described in the official
[Codex app-server documentation](https://learn.chatgpt.com/docs/app-server) and
[Claude status-line documentation](https://code.claude.com/docs/en/statusline).
Claude event names and fractional units are also documented in the official
[SDK types](https://raw.githubusercontent.com/anthropics/claude-agent-sdk-python/main/src/claude_agent_sdk/types.py)
and [wire parser](https://raw.githubusercontent.com/anthropics/claude-agent-sdk-python/main/src/claude_agent_sdk/_internal/message_parser.py).
Support was assessed from these references and installed source/help, without an
author live account read. Installed CLI or provider differences can leave usage unavailable.

## Verification and interface references

Fake CLI suite (no live calls):

```sh
cd v12 && just test-one tests.tools.test_provider_checks
```

The suite executes the real just recipe with fake CLIs and a disposable writable
XDG runtime directory. It covers spaces in paths, home selection, mixed results,
missing configuration/CLI/home, output bounds, timeout and interruption cleanup.
Usage cases cover the RPC handshake, notifications and unrelated response IDs,
reordered durations, invalid/stale values, missing buckets/windows, credits-only
data, server errors, early exit, malformed output and timeout descendant cleanup.
Claude cases also cover sparse events, session attribution, conflicting samples,
terminal failures, and collection from the existing ping without another process.
A parser-based Claude fake models variadic options and the positional prompt;
the old undelimited vector must fail while the corrected vector succeeds. This
is deterministic grammar coverage, not execution of Claude itself or proof of
the cause of any particular live failure.

CLI forms were checked against installed `codex exec --help`, `codex login
--help`, `claude --help`, and `claude auth status --help`, plus the official
[Codex command reference](https://developers.openai.com/codex/cli/reference),
[Codex non-interactive reference](https://developers.openai.com/codex/noninteractive)
and [Claude CLI reference](https://code.claude.com/docs/en/cli-reference).
