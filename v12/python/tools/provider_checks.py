"""Credential checks of the Baton broker sources, saved login only (no CLI); opt-in live checks of interactive homes.

Job 043 (owner): the default is the non-interactive Baton broker credentials. With
no configuration file the sources are discovered under
`~/.config/baton/broker/<label>` and checked in timing mode -- no CLI is ever
launched in a broker source. Live (CLI) checks of interactive homes run only
behind `--live` or an explicit `"mode": "live"` entry. Every account names the
credential SOURCE it read; credential contents are never printed.

Job 0J5 (owner 2026-12-28): every account also says which account it is and how
much allowance is left, read-only from the provider's own endpoints with the
login's CURRENT access token (read here, sent only in a request header, never
refreshed, never on a command line or in a child's environment).

Job 0JD (owner 2026-12-28): by default one table per provider, one row per login (its account email, the remaining
percentage of each window the provider returned, the weekly window's time left); a login that cannot be read shows
one short word (`expired`, `refused`, `undetermined`). `--details` prints each account's full block instead: every
reason, verdict and fix.
"""
from __future__ import annotations

import argparse
import collections
from datetime import datetime, timezone
import http.client
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.append(str(Path(__file__).resolve().parents[1] / 'src'))

from baton_v12.display_cells import cells  # noqa: E402  standard library only: the recipe runs plain python3
from tools import broker_accounts, broker_custody, command_errors, credential_broker, user_credentials  # noqa: E402

LIMIT = 1024 * 1024
PROMPT = 'Reply with pong. Do not use tools, inspect files, or perform any other action.'
# Selection must not accidentally become a check of an ambient API key/backend.
OVERRIDES = (
    'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'OPENAI_API_KEY', 'CODEX_API_KEY',
    'CODEX_ACCESS_TOKEN', 'OPENAI_BASE_URL', 'ANTHROPIC_API_KEY',
    'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'CLAUDE_CODE_OAUTH_TOKEN',
    'CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR', 'CLAUDE_CODE_USE_BEDROCK',
    'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY', 'CLAUDECODE',
)


def location(value):
    """A configured home: an absolute path, resolved to its real path. 06I (owner): Baton never expands `~`, in a
    configuration either; a home that holds one is refused with the home directory to write in its place."""
    if not isinstance(value, str) or not value or '\0' in value:
        raise ValueError('home must be an absolute path')
    if '~' in Path(value).parts:
        raise ValueError(f'home {value!r} holds a ~, which Baton never expands; write the full path '
                         f'(your home directory is {Path.home()})')
    if not Path(value).is_absolute():
        raise ValueError(f'home {value!r} must be an absolute path')
    return os.path.realpath(value)


def accounts_at(path):
    with path.open('rb') as source:
        raw = source.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError('configuration exceeds 1 MiB')
    doc = json.loads(raw)
    if not isinstance(doc, dict) or set(doc) != {'accounts'}:
        raise ValueError('configuration must contain only accounts')
    entries = doc['accounts']
    if not isinstance(entries, list) or not entries:
        raise ValueError('accounts must be a nonempty array')
    labels, result = set(), []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {'provider', 'label', 'home', 'mode'}:
            raise ValueError('each account needs provider, label, optional home and optional mode')
        # `timing` is for broker sources (Job 03B): the broker must stay the ONLY
        # refresher, so no CLI is launched there -- only the saved login is read.
        # Job 043: live is opt-in; an entry without a mode is `None` here and
        # becomes live only under `--live`.
        mode = entry.get('mode')
        if mode not in (None, 'live', 'timing'):
            raise ValueError('mode must be live or timing')
        provider, label = entry.get('provider'), entry.get('label')
        if provider not in ('codex', 'claude'):
            raise ValueError('provider must be codex or claude')
        if not isinstance(label, str) or not re.fullmatch(r'[\w .-]{1,64}', label, re.ASCII) or not label.strip() or label in labels:
            raise ValueError('labels must be unique, 1-64 letters/digits/spaces/dots/hyphens/underscores')
        labels.add(label)
        home = location(entry.get('home', str(Path.home() / ('.' + provider))))
        result.append((provider, label, home, mode))
    return result


def config_root():
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'baton'


# Resolved by `tools/broker_accounts.py`'s own rule (06I: a typed root as typed, never `~`-expanded).
BROKER_ROOT_ENV = 'BATON_BROKER_ROOT'
# The broker's own lock and in-flight marker beside a credential file
# (`credential_broker._lock_path` / `_inflight_path`).
BROKER_MARKERS = ('.broker-lock', '.broker-inflight')


def broker_root():
    """Where the Baton broker keeps its non-interactive credential sources."""
    return broker_accounts.root_of(argparse.Namespace(root=None))


def _inferred(source):
    """codex/claude from the label prefix, else from the credential file inside."""
    for provider in ('codex', 'claude'):
        if source.name.startswith(provider + '-'):
            return provider
    found = [provider for provider, name in (('codex', 'auth.json'), ('claude', '.credentials.json'))
             if (source / name).is_file()]
    return found[0] if len(found) == 1 else None


def discovered(root=None):
    """Broker sources as (provider, label, home, 'timing'), plus skipped names.

    A missing broker directory discovers nothing; a source whose provider
    cannot be inferred is reported by name and skipped (nothing is read)."""
    root = broker_root() if root is None else root
    accounts, skipped = [], []
    try:
        entries = sorted(one for one in root.iterdir() if one.is_dir())
    except OSError:
        return accounts, skipped
    for source in entries:
        # A login's staging (`LOGIN_STAGING`) is never a source, whatever it holds.
        provider = None if source.name.startswith(LOGIN_STAGING) else _inferred(source)
        if provider is None or not re.fullmatch(r'[\w .-]{1,64}', source.name, re.ASCII):
            skipped.append(source.name)
            continue
        accounts.append((provider, source.name, str(source), 'timing'))
    return accounts, skipped


INSTANCE_ENV = 'BATON_INSTANCE'
REGISTRY_ENV = 'BATON_CREDENTIAL_SOURCES'


def selected_root(instance=None, registry=None):
    """Job 049: (broker root, where it came from). An instance's registry names it explicitly."""
    registries = [registry] if registry else broker_custody.instance_registries(instance) if instance else []
    if instance and not registries:
        raise ValueError(f'instance {instance} names no credential-sources registry')
    roots = {}
    for place in registries:
        held = user_credentials._registry(user_credentials._proved_read(
            place, limit=user_credentials.MAX_REGISTRY_BYTES, what=f'credential source registry {place!r}'))
        brokered = [one for one in held if one.get('format') in credential_broker.BROKER_FORMATS]
        if brokered and 'broker_root' in brokered[0]:
            roots.setdefault(brokered[0]['broker_root'], []).append(f'named by {shown(place)}')
        elif brokered:
            derived = credential_broker.root_of_source(brokered[0]['path']) or os.path.dirname(brokered[0]['path'])
            roots.setdefault(derived, []).append(f'derived from {shown(place)}; name it there as "broker_root"')
    if len(roots) > 1:
        raise ValueError('the instance registries name more than one broker root: ' + ', '.join(sorted(roots)))
    if roots:
        (root, origins), = roots.items()
        return Path(root), '; '.join(origins)
    if os.environ.get(BROKER_ROOT_ENV):
        return broker_root(), f'${BROKER_ROOT_ENV}'
    return broker_root(), 'default; name an instance with --instance to use its registry'


def in_broker(home, root=None):
    """A broker source: under the broker root, or -- whatever its root -- a
    home holding the broker's own lock or in-flight marker."""
    try:
        Path(home).resolve().relative_to((broker_root() if root is None else Path(root)).resolve())
        return True
    except ValueError:
        pass
    try:
        return any(one.name.endswith(BROKER_MARKERS) for one in Path(home).iterdir())
    except OSError:
        return False


def fix_line(args, instance, *, root=None):
    """06I: the run that was refused, as it will work, runnable from anywhere: this file by full path with the
    options that were given (their paths as resolved at entry), WITHOUT the configuration it is fixing -- neither
    --config nor an inherited PROVIDER_CHECKS_CONFIG -- and, when `root` is given, that broker root in full."""
    import shlex
    environment = ['-u', 'PROVIDER_CHECKS_CONFIG'] + ([BROKER_ROOT_ENV + '=' + str(root)] if root is not None else [])
    words = ['--timeout', format(args.timeout, 'g')] + (['--live'] if args.live else [])
    words += ['--instance', instance] if instance else []
    words += ['--credential-sources', args.credential_sources] if args.credential_sources else []
    return shlex.join(['env', *environment, 'python3', str(Path(__file__).resolve()), *words])


# 06I: the account a retry logs in first when there is nothing to check yet (the owner may rename it before running).
FIRST_ACCOUNT = 'claude-main'


def usable_fix(args, instance, root, *, typed_root=False):
    """06I (owner): a printed retry is the run that works. The run without a typed configuration reads the default
    configuration, else the broker sources under `root`. So it is printed as it stands only when one of those is
    usable; first, in the same line: a default configuration that exists and is invalid (selected explicitly or
    not) is set aside under a new name -- never reloaded, never deleted -- and with no broker source either, the one
    step that creates a source (the root and one account directory, logged in by broker_accounts)."""
    import shlex
    retry = fix_line(args, instance, root=root if typed_root else None)
    steps = []
    default = config_root() / 'provider-checks.json'
    if os.path.lexists(default):
        try:
            accounts_at(default)
            return retry
        except (OSError, ValueError):
            aside = str(default) + '.invalid-' + time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
            steps.append(['test', '!', '-e', aside])
            steps.append(['mv', '-T', str(default), aside])
    if not discovered(Path(root))[0]:
        steps += broker_accounts.created(root, [FIRST_ACCOUNT])
    return ' && '.join([shlex.join(step) for step in steps] + [retry])


def shown(path):
    """A source path for display, `~`-abbreviated under HOME."""
    try:
        return '~/' + str(Path(path).relative_to(Path.home()))
    except ValueError:
        return str(path)


def child_environment(provider, home):
    env = os.environ.copy()
    for name in OVERRIDES:
        env.pop(name, None)
    env['CODEX_HOME' if provider == 'codex' else 'CLAUDE_CONFIG_DIR'] = home
    env['NO_COLOR'] = '1'
    return env


def commands(provider):
    if provider == 'codex':
        return (['codex', 'login', 'status'],
                ['codex', 'exec', '--json', '--ephemeral', '--ignore-user-config',
                 '--ignore-rules', '--skip-git-repo-check', '--sandbox', 'read-only', PROMPT])
    return (['claude', 'auth', 'status', '--json'],
            ['claude', '--print', '--output-format', 'stream-json', '--verbose', '--no-session-persistence',
             '--tools', '', '--disable-slash-commands', '--setting-sources', '',
             '--settings', '{"disableAllHooks":true}', '--strict-mcp-config',
             '--mcp-config', '{"mcpServers":{}}', '--', PROMPT])


def kill_group(process, sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def run(argv, env, cwd, seconds, *, rate_limits=False):
    """Drain bounded output; kill the private process group on every exit path."""
    try:
        process = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.PIPE if rate_limits else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
    except FileNotFoundError:
        return None, '', '', 'missing-cli'
    except OSError:
        return None, '', '', 'launch-error'
    captured = {'stdout': bytearray(), 'stderr': bytearray()}
    status = None
    deadline = time.monotonic() + seconds
    pending = bytearray()
    response = None
    waiting_id = 1
    def send(message):
        process.stdin.write(json.dumps(message).encode() + b'\n')
        process.stdin.flush()
    try:
        if rate_limits:
            send({'id': 1, 'method': 'initialize', 'params': {
                'clientInfo': {'name': 'baton_provider_checks', 'version': '1'}}})
        with selectors.DefaultSelector() as selector:
            for stream, name in ((process.stdout, 'stdout'), (process.stderr, 'stderr')):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            while selector.get_map() or process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status = 'timeout'
                    break
                for key, _ in selector.select(min(remaining, 0.1)):
                    data = os.read(key.fileobj.fileno(), 65536)
                    if not data:
                        selector.unregister(key.fileobj)
                    else:
                        captured[key.data].extend(data)
                    if rate_limits and key.data == 'stdout':
                        pending.extend(data)
                if sum(map(len, captured.values())) > LIMIT:
                    status = 'output-limit'
                    break
                if rate_limits:
                    while b'\n' in pending:
                        line, _, pending = pending.partition(b'\n')
                        message = json.loads(line)
                        if not isinstance(message, dict):
                            raise ValueError('invalid RPC message')
                        # Ignore notifications and unrelated replies. A reply must
                        # have our integer id, a result, and no competing error.
                        if type(message.get('id')) is not int or message['id'] != waiting_id:
                            continue
                        if 'error' in message:
                            status = 'provider-error'
                            break
                        if not isinstance(message.get('result'), dict):
                            raise ValueError('invalid RPC result')
                        if waiting_id == 1:
                            send({'method': 'initialized', 'params': {}})
                            send({'id': 2, 'method': 'account/rateLimits/read'})
                            waiting_id = 2
                        else:
                            response = message['result']
                            break
                    if status or response is not None:
                        break
    except (OSError, ValueError):
        status = 'transport-error'
    finally:
        # Includes descendants left behind after a leader exits or closes pipes.
        kill_group(process, signal.SIGTERM)
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        kill_group(process, signal.SIGKILL)
        process.wait()
        process.stdout.close()
        process.stderr.close()
        if process.stdin is not None:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
    if rate_limits:
        return (0, json.dumps(response), '', None) if response is not None else (process.returncode, '', '', status or 'missing-response')
    return (process.returncode, captured['stdout'].decode('utf-8', 'replace'),
            captured['stderr'].decode('utf-8', 'replace'), status)


def failure(text, code):
    text = text.lower()
    # Fixed messages only: parser output can contain private paths or values.
    if any(word in text for word in ('invalid mcp configuration', '--mcp-config validation failed', 'error parsing mcp config', 'failed to parse mcp config')):
        return 'invocation-error (MCP config; check probe argv and docs/PROVIDER-CHECKS.md)'
    if any(word in text for word in ('invalid json provided to --settings', 'invalid --setting-sources', 'error processing --settings')):
        return 'invocation-error (settings; check probe argv and docs/PROVIDER-CHECKS.md)'
    if any(word in text for word in ('unknown option', 'unrecognized option', 'unexpected argument', 'requires an argument', 'missing required argument')):
        return 'invocation-error (CLI options; check installed CLI --help and docs/PROVIDER-CHECKS.md)'
    if any(word in text for word in ('usage limit', 'rate limit', 'rate_limit', 'quota', 'insufficient_quota', '429', 'credit balance')):
        return 'usage-limited'
    if any(word in text for word in ('not logged in', 'unauthorized', 'authentication', 'invalid api key', 'invalid_api_key', 'token expired', '401')):
        return 'authentication-error'
    return f'failed (unclassified; exit={code}; check CLI version and docs/PROVIDER-CHECKS.md)'


def classify(provider, phase, result):
    code, out, err, status = result
    if status:
        return status
    if phase == 'login' and provider == 'codex':
        if code == 0 and 'logged in' in (out + err).lower() and 'not logged in' not in (out + err).lower():
            return 'ok'
        return failure(out + err, code) if code else 'inconclusive'
    try:
        if provider == 'claude':
            if phase == 'login':
                doc = json.loads(out)
                if not isinstance(doc, dict):
                    return 'inconclusive'
                if code == 0 and doc.get('loggedIn') is True:
                    return 'ok'
                if doc.get('loggedIn') is False:
                    return 'not-logged-in'
            else:
                _, doc = claude_events(out)
                if doc is None:
                    # R1 (review 2026-09-25T14-07-55Z): stdout carries the
                    # provider's structured diagnostic, so dropping it here made
                    # a recognized failure unclassified. `failure` returns fixed
                    # sanitized text, and success still needs a unique terminal
                    # result below, so including `out` classifies without
                    # disclosing anything or relaxing success.
                    return failure(out + err, code) if code else 'inconclusive'
                if code == 0 and doc.get('subtype') == 'success' and doc.get('is_error') is False and isinstance(doc.get('result'), str) and doc['result'].strip():
                    return 'ok'
            if code != 0 or doc.get('is_error') is True:
                return failure(json.dumps(doc) + err, code)
        else:
            events = [json.loads(line) for line in out.splitlines() if line.strip()]
            if any(not isinstance(event, dict) for event in events):
                return 'inconclusive'
            if code != 0 or any(e.get('type') in ('error', 'turn.failed') for e in events):
                return failure(out + err, code)
            completed = any(e.get('type') == 'turn.completed' for e in events)
            messages = [e.get('item') for e in events if e.get('type') == 'item.completed']
            if completed and any(isinstance(item, dict) and item.get('type') == 'agent_message' and isinstance(item.get('text'), str) and item['text'].strip() for item in messages):
                return 'ok'
    except (ValueError, TypeError):
        pass
    return failure(out + err, code) if code else 'inconclusive'


def claude_events(out):
    events = [json.loads(line) for line in out.splitlines() if line.strip()]
    if any(not isinstance(event, dict) for event in events):
        raise ValueError('invalid stream event')
    results = [event for event in events if event.get('type') == 'result']
    return events, results[0] if len(results) == 1 else None


# 0J5: Claude's window keys, from its live stream and its usage endpoint alike, with the names the live check always
# printed. 0JD (copilot 2026-12-28, class rule): an ALLOW-LIST -- only these two keys (and, in the usage answer, its
# `limits` per-model entries) are windows; every other key (spend, dollars, a breakdown, any future key) is none.
CLAUDE_WINDOWS = {'five_hour': ('session', 300), 'seven_day': ('weekly', 10080)}


def claude_window(key):
    """(name, minutes) of one Claude window key, or None: only `CLAUDE_WINDOWS` are windows."""
    return CLAUDE_WINDOWS.get(key) if type(key) is str else None


def claude_allowance(result, observed):
    empty = allowance(None, observed)
    _, out, _, status = result
    if status:
        return empty
    try:
        events, terminal = claude_events(out)
    except (ValueError, TypeError):
        return empty
    if terminal is None:
        return empty
    session = terminal.get('session_id')
    if not isinstance(session, str) or not session:
        return empty
    # All explicitly attributed events must belong to this terminal's session.
    if any('session_id' in e and e['session_id'] != session for e in events):
        return empty
    seen, conflicts = {}, set()
    for event in events:
        if event.get('type') != 'rate_limit_event':
            continue
        if event.get('session_id') != session:
            return empty
        info = event.get('rate_limit_info')
        if not isinstance(info, dict):
            continue
        # Current CLIs report every window under unifiedWindows; older ones one window per event.
        unified = info.get('unifiedWindows')
        if isinstance(unified, dict):
            entries = [(kind, value) for kind, value in unified.items() if isinstance(value, dict)]
        else:
            entries = [(info.get('rateLimitType'), info)]
        for kind, entry in entries:
            named = claude_window(kind)
            if named is None:
                continue
            used = entry.get('utilization')
            # The stream reports a fraction; `window_of` takes a percentage.
            window = window_of(used * 100 if type(used) in (int, float) and 0 <= used <= 1 else None,
                               entry.get('resetsAt'), named[1], observed)
            if named[0] in seen and seen[named[0]] != window:
                conflicts.add(named[0])
            seen[named[0]] = window
    empty.update((name, window) for name, window in seen.items() if name not in conflicts)
    return empty


def utc_time(epoch):
    if type(epoch) not in (int, float) or not 0 <= epoch <= 253402300799:
        return None
    try:
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    except (ValueError, OverflowError, OSError):
        return None


def window_of(used, reset, minutes, observed):
    """0J5: THE one validation of a window: `used` a percentage 0-100, `reset` epoch seconds. A reset at or before
    `observed` makes the remaining unknown (the sample is stale); an invalid reset is only not reported."""
    reset = reset if utc_time(reset) is not None else None
    valid = type(used) in (int, float) and 0 <= used <= 100
    stale = reset is not None and reset <= observed
    return {'remaining': 100 - used if valid and not stale else None, 'reset': reset, 'minutes': minutes,
            'reason': 'stale-reset' if stale else 'reported' if valid else 'invalid-percentage'}


def allowance(result, observed):
    """Return only validated subscription fields, never tokens or credits. No usable `codex` bucket is an empty one:
    `bucket_windows` alone builds the unavailable windows."""
    bucket = None
    if not isinstance(result, dict):
        pass
    elif 'rateLimitsByLimitId' in result and result['rateLimitsByLimitId'] is not None:
        buckets = result['rateLimitsByLimitId']
        bucket = buckets.get('codex') if isinstance(buckets, dict) else None
    else:
        bucket = result.get('rateLimits')
    if not isinstance(bucket, dict) or bucket.get('limitId') not in (None, 'codex'):
        bucket = {}
    return bucket_windows(bucket, observed)


def bucket_windows(bucket, observed):
    """One app-server rate-limit bucket's session and weekly windows (by duration, never by position)."""
    windows = {kind: {'remaining': None, 'reset': None, 'minutes': None, 'reason': 'unavailable'}
               for kind in ('session', 'weekly')}
    seen = set()
    for position in ('primary', 'secondary'):
        window = bucket.get(position)
        if not isinstance(window, dict):
            continue
        minutes = window.get('windowDurationMins')
        if type(minutes) is not int:
            continue
        kind = 'weekly' if minutes == 10080 else 'session' if 0 < minutes < 1440 else None
        if kind is None:
            continue
        if kind in seen:
            windows[kind] = {'remaining': None, 'reset': None, 'minutes': None, 'reason': 'ambiguous-windows'}
            continue
        seen.add(kind)
        windows[kind] = window_of(window.get('usedPercent'), window.get('resetsAt'), minutes, observed)
    return windows


def safe_name(value):
    """A provider-reported name a window may be called by, or None: short words of letters, digits, `.`, `_`, `-`."""
    value = display(value)
    return value if value and len(value) <= 40 and re.fullmatch(r'[\w.-]+( [\w.-]+)*', value, re.ASCII) else None


def feature_windows(windows, features, observed):
    """0J5: `windows` plus every usable window of each additional (per-feature) limit, named `<limit> <kind>`.
    `features`: (feature id, its name or None, its app-server-shaped bucket). A name two features share, or a
    missing name, is spelled with the feature's id, so no feature's window replaces another's."""
    safe = safe_name
    features = [(safe(feature), safe(name), bucket) for feature, name, bucket in features if type(bucket) is dict]
    names = collections.Counter(name for _, name, _ in features)
    for feature, name, bucket in features:
        label = name if name and names[name] == 1 else f'{name} ({feature})' if name and feature else feature
        for kind, window in bucket_windows(bucket, observed).items() if label else ():
            if window['remaining'] is not None:
                windows.setdefault(label + ' ' + kind, window)
    return windows


def codex_limits(result, observed):
    """The app-server answer's windows: the `codex` bucket's, then every other bucket it lists, by its limit name."""
    buckets = result.get('rateLimitsByLimitId') if isinstance(result, dict) else None
    features = [(key, bucket.get('limitName'), bucket) for key, bucket in buckets.items()
                if key != 'codex' and type(bucket) is dict] if type(buckets) is dict else []
    return feature_windows(allowance(result, observed), features, observed)


def live_usage(provider, home, cwd, seconds, live_result=None):
    """Optional informational query, separate from login/live pass/fail: (windows, observed, reason)."""
    result = None
    reason = None
    if provider == 'claude':
        observed = time.time()
        return (claude_allowance(live_result, observed) if live_result is not None else allowance(None, observed)), observed, None
    if provider == 'codex':
        if not Path(home).is_dir():
            reason = 'missing-home'
        else:
            _, text, _, status = run(['codex', 'app-server', '--listen', 'stdio://'],
                                    child_environment(provider, home), cwd, seconds, rate_limits=True)
            reason = status
            if status is None:
                result = json.loads(text)
    observed = time.time()
    return codex_limits(result, observed), observed, reason


def login_account(provider, home, root, instance=None):
    """06Q: (account, broker, selector) for the broker's one long-term login decision and fix.

    `account login --instance I` acts on I's OWN broker root (the one I's registry names), so
    it is named only when this home lies directly in that root -- never because a
    `--credential-sources` or environment override selected another root to check."""
    broker = in_broker(home, root)
    own = None
    if instance and broker:
        try:
            own = selected_root(instance)[0]
        except (OSError, ValueError, user_credentials.SourceRefusal):
            own = None
    same = own is not None and os.path.realpath(Path(home).parent) == os.path.realpath(own)
    # 06I: `instance` was resolved to its real path at entry (`main`); it is passed on as it is.
    return broker_accounts.Account(Path(home), provider), broker, (instance if same else None)


def readable_time(value):
    return value.replace('T', ' ').removesuffix('Z') + ' UTC'


def time_left(reset, now):
    """0J5 (owner 2026-12-28): THE one rendering of the time left until a reset, for every window of every account:
    days, hours and whole minutes, leading zero units dropped ("2d 4h 13m", "45m", "under 1m"); None once passed."""
    if reset <= now:
        return None
    minutes = int((reset - now) // 60)
    if not minutes:
        return 'under 1m'
    days, rest = divmod(minutes, 1440)
    units = [(days, 'd'), *zip(divmod(rest, 60), 'hm')]
    while units[0][0] == 0:
        units.pop(0)
    return ' '.join(f'{value}{unit}' for value, unit in units)


def resets_in(reset, now):
    left = time_left(reset, now)
    return 'resets in ' + left if left else 'reset time passed'


def returned(windows):
    """The windows a report shows: each with a usable percentage, and each the usage endpoint returned (`returned`)
    even without one."""
    return {kind: window for kind, window in windows.items() if window['remaining'] is not None or window.get('returned')}


def render_usage(windows, observed, reason=None):
    """THE one rendering of remaining allowance, for every source: "Weekly: 20% remaining; resets in 2d 4h 13m"."""
    # Unknowns remain in the validated data, but are omitted from human output.
    if reason:
        return []
    lines = []
    for kind, window in returned(windows).items():
        reset = resets_in(window['reset'], observed) if window['reset'] is not None else 'reset not reported'
        left = 'remaining not reported' if window['remaining'] is None else f"{window['remaining']:g}% remaining"
        lines.append(f"{kind[:1].upper() + kind[1:]}: {left}; {reset}")
    return lines


# 0J5 (owner 2026-12-28): which account a login is and how much is left, read-only, only from the provider's own
# endpoints. The access token is the login's CURRENT one, read in this process (`saved_access`) and sent only in the
# Authorization header: never refreshed (a broker source's custody is the broker's; a refresh would rotate it behind
# its back), never printed, never on a command line or in a child's environment. No answer changes the exit code.
CLAUDE_PROFILE_URL = 'https://api.anthropic.com/api/oauth/profile'
# The endpoint the Claude CLI's own usage display reads, called the same way.
CLAUDE_USAGE_URL = 'https://api.anthropic.com/api/oauth/usage'
CLAUDE_HEADERS = {'anthropic-beta': 'oauth-2025-04-20'}
# The id token claims Codex itself reads a login's identity from (`login/src/token_data.rs`).
# The endpoint the Codex CLI reads its ChatGPT rate limits from (its backend client's `/wham/usage`).
CODEX_USAGE_URL = 'https://chatgpt.com/backend-api/wham/usage'
CODEX_AUTH_CLAIM = 'https://api.openai.com/auth'
CODEX_PROFILE_CLAIM = 'https://api.openai.com/profile'
HTTP_TIMEOUT = 10
REFRESHING = 'token refreshing, retry later'


# 0JD (owner 2026-12-28): the one short word a table row shows in place of its numbers. `expired`: the saved token's
# own expiry has passed (its next use refreshes it); `refused`: the provider named the login and refused its usage;
# `undetermined`: anything else -- no answer, a timeout, another refusal, nothing usable reported, a login that needs
# its fix. The reason (and any fix) is under --details.
EXPIRED, REFUSED, UNDETERMINED = 'expired', 'refused', 'undetermined'


class Unknown(Exception):
    """Why an account's identity or allowance is unknown: this tool's own fixed words, never provider content.
    `status`: the HTTP status the provider refused with, if it did; `word`: its short table word."""

    def __init__(self, words, status=None, word=UNDETERMINED):
        super().__init__(words)
        self.status, self.word = status, word


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect is an answer (HTTP 3xx), never another host handed the token


def provider_opener(request, timeout):
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def provider_answer(url, token, opener, timeout, headers=None):
    """The JSON object one read-only GET of a provider endpoint answers; Unknown (a 401 a token mid-refresh)."""
    request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json',
                                                   'User-Agent': 'baton-provider-checks', **(headers or {})})
    try:
        with opener(request, timeout) as answer:
            raw = answer.read(LIMIT + 1)
    except urllib.error.HTTPError as refusal:
        refusal.close()
        raise Unknown(REFRESHING if refusal.code == 401 else f'the provider answered HTTP {refusal.code}', refusal.code) from None
    except urllib.error.URLError as failure:
        if isinstance(failure.reason, TimeoutError):
            raise Unknown(f'no answer within {timeout:g} seconds') from None
        raise Unknown('the provider could not be reached') from None
    except TimeoutError:
        raise Unknown(f'no answer within {timeout:g} seconds') from None
    except (OSError, http.client.HTTPException, ValueError):
        raise Unknown('the provider could not be reached') from None
    if len(raw) > LIMIT:
        raise Unknown('the provider answer exceeds 1 MiB')
    try:
        document = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        document = None
    if type(document) is not dict:
        raise Unknown('the provider answer is not a JSON object')
    return document


def saved_access(account, observed):
    """The saved login's current `broker_accounts.Access` (the broker module's reading, never the refresh token)."""
    if not os.path.lexists(account.source):
        raise Unknown('no saved login (' + account.spec['file'] + ')')
    try:
        access = account.access(observed)
    except credential_broker.BrokerRefusal as refusal:
        raise Unknown(str(refusal)) from None
    if access is None:
        raise Unknown('the saved access token has expired; its next use refreshes it', word=EXPIRED)
    return access


def display(value):
    """A provider-reported name for display, or None: printable text only."""
    return value if type(value) is str and 0 < len(value) <= 200 and value.isprintable() else None


def claude_identity(access, opener, timeout):
    profile = provider_answer(CLAUDE_PROFILE_URL, access.token, opener, timeout, CLAUDE_HEADERS)
    account, organization = profile.get('account'), profile.get('organization')
    return (display(account.get('email')) if type(account) is dict else None,
            display(organization.get('name')) if type(organization) is dict else None)


def codex_identity(access):
    """Codex says who a login is in its saved id token, as Codex reads it: the email claim, else the profile claim's;
    the organization is the default one the auth claim lists, if any (a plan is no organization). No network."""
    try:
        claims = credential_broker._jwt_claims(access.id_token, 'the saved id token')
    except credential_broker.BrokerRefusal as refusal:
        raise Unknown(str(refusal)) from None
    profile, auth = claims.get(CODEX_PROFILE_CLAIM), claims.get(CODEX_AUTH_CLAIM)
    email = display(claims.get('email')) or (display(profile.get('email')) if type(profile) is dict else None)
    listed = auth.get('organizations') if type(auth) is dict else None
    listed = [one for one in listed if type(one) is dict] if type(listed) is list else []
    # Only the one marked default, or the only one listed: of several unmarked memberships none is this login's.
    default = [one for one in listed if one.get('is_default') is True] or (listed if len(listed) == 1 else [])
    return email, display(default[0].get('title')) if default else None


def claude_used(entry, used, minutes, observed):
    """One Claude usage window from its USED percentage (a spent one, at or past 100, has 0% left)."""
    used = 100 if type(used) in (int, float) and used > 100 and math.isfinite(used) else used
    return dict(window_of(used, instant(entry.get('resets_at')), minutes, observed), returned=True)


def claude_usage(access, opener, timeout):
    """(windows, observed): EVERY window the usage endpoint returns -- five-hour, seven-day and each per-model
    one -- observed when the answer arrived, each shown even when its percentage is unusable. Only `CLAUDE_WINDOWS`
    keys are read (`claude_window`). 0JD (owner 2026-12-28): the per-model windows are the `limits` list's
    `weekly_scoped` entries, each named after its model (`Fable`; `percent` is used); its `weekly_all` is the seven-day
    window, kept once; any other kind or group is ignored. Owner 2026-12-28: no
    dollar, credit or spend field (`extra_usage`, ...) is ever read -- the subscriptions are fixed-cost."""
    answer = provider_answer(CLAUDE_USAGE_URL, access.token, opener, timeout, CLAUDE_HEADERS)
    observed = time.time()
    windows = {}
    for key, entry in answer.items():
        named = claude_window(key)
        if named is None or type(entry) is not dict or named[0] in windows:
            continue
        # An incomplete window (no utilization, no reset) is one with nothing reported, never a failure of the report.
        windows[named[0]] = claude_used(entry, entry.get('utilization'), named[1], observed)
    limits = answer.get('limits')
    for entry in limits if type(limits) is list else ():
        if type(entry) is not dict or entry.get('group') != 'weekly':
            continue
        scope = entry.get('scope')
        model = scope.get('model') if type(scope) is dict else None
        name = safe_name(model.get('display_name')) if type(model) is dict else None
        kind = 'weekly' if entry.get('kind') == 'weekly_all' else name if entry.get('kind') == 'weekly_scoped' else None
        if kind and kind not in windows:
            windows[kind] = claude_used(entry, entry.get('percent'), 10080, observed)
    return windows, observed


PER_MODEL_ABSENT = 'per-model: not reported'


def instant(text):
    """Epoch seconds of an RFC 3339 instant with a zone (the broker's own reading); None otherwise."""
    try:
        return credential_broker._instant(text)
    except credential_broker.BrokerRefusal:
        return None


def wham_bucket(limits):
    """One ChatGPT `rate_limit` (primary and secondary window) in the app-server's bucket shape."""
    bucket = {}
    for position, key in (('primary', 'primary_window'), ('secondary', 'secondary_window')):
        window = limits.get(key) if type(limits) is dict else None
        if type(window) is dict:
            seconds = window.get('limit_window_seconds')
            bucket[position] = {'usedPercent': window.get('used_percent'), 'resetsAt': window.get('reset_at'),
                                'windowDurationMins': seconds // 60 if type(seconds) is int and seconds % 60 == 0 else None}
    return bucket


def codex_usage(access, opener, timeout):
    """(windows, observed): the account's ChatGPT windows and every additional (per-feature) limit the answer lists,
    each named after its limit (`<limit> session`, `<limit> weekly`), as the Codex client reads them."""
    answer = provider_answer(CODEX_USAGE_URL, access.token, opener, timeout,
                             {'ChatGPT-Account-Id': access.account_id} if display(access.account_id) else None)
    observed = time.time()
    extra = answer.get('additional_rate_limits')
    features = [(limit.get('metered_feature'), limit.get('limit_name'), wham_bucket(limit.get('rate_limit')))
                for limit in (extra if type(extra) is list else ()) if type(limit) is dict]
    return feature_windows(bucket_windows(wham_bucket(answer.get('rate_limit')), observed), features, observed), observed


def table_row(word=None):
    """0JD: one login's table row before it is read: no account, no window, `word` (`provider_table`)."""
    return {'account': None, 'windows': {}, 'observed': None, 'word': word}


def measured(row, windows, observed):
    """0JD: a row's reading of `windows`: those a report shows (`returned`); `undetermined` unless one of them has a
    usable percentage (an entirely unreported allowance is not a reading) -- or `expired` when the saved token's own
    expiry was already found passed."""
    shown = returned(windows)
    row.update(windows=shown, observed=observed,
               word=None if any(window['remaining'] is not None for window in shown.values()) else row['word'] or UNDETERMINED)


def account_lines(account, opener, timeout, *, usage, selector=None):
    """0J5: (lines, row). `account: <email> | <organization>` and, with `usage`, every window's remaining allowance --
    each `unknown: <why>` when it cannot be known (a 401: the token is mid-refresh). Never a failure of the check.
    0JD: `row` is the same reading for the table: the account's email, its windows (with `observed`) and, when its
    allowance cannot be read, the short word (`Unknown.word`)."""
    row = table_row()
    try:
        access = saved_access(account, time.time())
    except Unknown as why:
        row['word'] = why.word
        return ['account: unknown: ' + str(why)] + (['usage: unknown: ' + str(why)] if usage else []), row
    identified = True
    try:
        email, organization = claude_identity(access, opener, timeout) if account.provider == 'claude' else codex_identity(access)
        if email is None and organization is None:
            raise Unknown('the provider names no account')
        lines = [f"account: {email or 'email not reported'} | {organization or 'organization not reported'}"]
        row['account'] = email
    except Unknown as why:
        identified = False  # only an account the provider actually named makes a usage 401 a refusal of it
        lines = ['account: unknown: ' + str(why)]
    if usage:
        try:
            windows, observed = (claude_usage if account.provider == 'claude' else codex_usage)(access, opener, timeout)
            lines += render_usage(windows, observed) or ['usage: unknown: the provider reports no usable window']
            measured(row, windows, observed)
            # Any Claude usage answer without a per-model window says so, an all-null one included.
            if account.provider == 'claude' and set(windows) <= {'session', 'weekly'}:
                lines.append(PER_MODEL_ABSENT)
        except Unknown as why:
            # Owner 2026-12-28: the token is current (its own expiry has not passed) and the account was named, so a
            # usage 401 is a refusal of this account, not a refresh in flight.
            refused = why.status == 401 and identified
            lines.append(usage_refused(account, selector) if refused else 'usage: unknown: ' + str(why))
            row['word'] = REFUSED if refused else why.word
    # Nothing a provider answered is printed if it holds this login's own token (an echo is never displayed): not in
    # a line, and not in the row its words came from.
    secrets = [one for one in (access.token, access.id_token) if one]
    shown = []
    for line in lines:
        if not any(secret in line for secret in secrets):
            shown.append(line)
        elif line.startswith('account: '):
            row['account'] = None
            shown.append('account: unknown: the provider answer echoes the token')
        else:
            row.update(windows={}, word=UNDETERMINED)
            shown.append('usage: unknown: the provider answer echoes the token')
    return shown, row


def usage_refused(account, selector):
    """The usage refusal of a login the provider still names: its subscription may have ended; the confirming command."""
    check = command_errors.shown(['account', 'check', account.name, '--instance', str(selector) if selector else '<instance.json>'])
    return f'usage: refused by the provider (HTTP 401) -- the subscription may have ended; {check} to confirm'


# Blocks are grouped by provider, in this order (owner 2026-12-28).
PROVIDER_ORDER = ('claude', 'codex')


def table_lines(headers, rows):
    """THE one table renderer: columns left-aligned, two spaces apart, each as wide as its widest cell. A row with
    another number of cells than headers ends in a cell that spans the rest, or follows the last column (it sets no
    column's width). Widths are display cells."""
    widths = [cells(header) for header in headers]
    for row in rows:
        for column, cell in enumerate(row if len(row) == len(headers) else row[:-1]):
            widths[column] = max(widths[column], cells(cell))
    def line(row):
        fixed = row if len(row) == len(headers) else row[:-1]
        return '  '.join([cell + ' ' * (width - cells(cell)) for cell, width in zip(fixed, widths)] + row[len(fixed):]).rstrip()
    return [line(row) for row in [headers, *rows]]


def window_column(kind, window):
    """A window's column, its header upper-cased: a five-hour session window is `5-hour` (`session` -> `5-HOUR`,
    `fable weekly` -> `FABLE WEEKLY`). Columns are told apart by this name, never by the upper-cased header, so
    names differing only in case keep their own readings."""
    return re.sub(r'(^| )session$', r'\g<1>5-hour', kind) if window['minutes'] == 300 else kind


def provider_table(provider, rows):
    """0JD (owner 2026-12-28): one provider's table. `rows`: (login, row) as `account_lines` builds it. A column appears
    only when some row fills it -- a window's when some row has its percentage, RESETS (the weekly window's time left)
    when some row has one; a row with a word shows only it, in place of the numbers."""
    titles = {}
    for _, row in rows:
        for kind, window in row['windows'].items():
            if window['remaining'] is not None:
                titles.setdefault(window_column(kind, window), {'session': 0, 'weekly': 1}.get(kind, 2))
    columns = sorted(titles, key=titles.get)   # five-hour, weekly, then each per-model one as first returned
    def resets(row):
        weekly = None if row['word'] else row['windows'].get('weekly')
        return time_left(weekly['reset'], row['observed']) if weekly and weekly['reset'] is not None else None
    with_resets = any(resets(row) for _, row in rows)
    rows_cells = []
    for login, row in rows:
        if row['word']:
            rows_cells.append([login, row['account'] or '-', row['word']])
            continue
        shown = {window_column(kind, window): window for kind, window in row['windows'].items()}
        rows_cells.append([login, row['account'] or '-',
                           *(f"{shown[title]['remaining']:g}%" if title in shown and shown[title]['remaining'] is not None else '-'
                             for title in columns), *([resets(row) or '-'] if with_resets else [])])
    # A header is its column upper-cased, unless that would make two headers alike: then each keeps its own case.
    headers = collections.Counter(column.upper() for column in columns)
    return [provider.upper()] + table_lines(['LOGIN', 'ACCOUNT', *(column.upper() if headers[column.upper()] == 1 else column
                                                                   for column in columns), *(['RESETS'] if with_resets else [])], rows_cells)


# `broker_accounts.login_one` stages each login in a hidden `.login-<account>-*` directory beside the sources.
LOGIN_STAGING = '.login-'


def skipped_lines(names, root):
    """(each skipped name's line, the stagings line): a login's leftover staging directory is no source: they are
    counted, in one line (none when there are none)."""
    stagings = [name for name in names if name.startswith(LOGIN_STAGING)]
    lines = [f'skipped broker source {name!r}: provider not inferable (name it codex-<x> or claude-<x>)'
             for name in names if not name.startswith(LOGIN_STAGING)]
    return lines, [f'{len(stagings)} unfinished login stagings under {shown(root)} (leftovers of interrupted logins)'] if stagings else []


def main(argv=None, *, opener=None):
    """`opener(request, timeout)`: what reads a provider endpoint (`provider_opener`; tests inject a fake)."""
    opener = opener or provider_opener
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--timeout', type=float, default=45, help='seconds per check (default 45, max 300)')
    parser.add_argument('--live', action='store_true',
                        help='opt in: live CLI checks of configured interactive homes whose entry names no mode')
    parser.add_argument('--instance', help=f'instance.json whose credential registry names the broker root (default ${INSTANCE_ENV})')
    parser.add_argument('--credential-sources', help=f'a credential-sources registry naming the broker root (default ${REGISTRY_ENV})')
    parser.add_argument('--details', action='store_true', help="each account's full block (source, login, account, every window) instead of the tables")
    args = parser.parse_args(argv)
    said = []
    def say(text, *, details=False, error=False):
        """One report line. 0JD (copilot 2026-12-28, class rule): stdout by default holds only the tables, the
        unfinished-stagings line and the summary; every other notice (`details`) is said under --details; an
        actionable finding (`error`: custody, a refused contract) goes to stderr, with its fix."""
        if error:
            print(text, file=sys.stderr, flush=True)
        elif args.details or not details:
            said.append(text)
            print(text, flush=True)
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 300:
        parser.error('--timeout must be greater than zero and at most 300')
    # Job 049: the broker root this instance uses, where it came from, its
    # contract, and every second copy of its accounts in the known locations.
    # 06I (owner): every typed path -- option or environment -- is resolved ONCE, here, to its real path, and only
    # that is passed on (`/lib/../x` is the link's parent's `x`, never the lexical `/x`).
    instance = args.instance or os.environ.get(INSTANCE_ENV) or None
    instance = os.path.realpath(instance) if instance else None
    typed_sources = args.credential_sources or os.environ.get(REGISTRY_ENV) or None
    args.credential_sources = os.path.realpath(typed_sources) if typed_sources else None
    try:
        root, origin = selected_root(instance, args.credential_sources)
    except (OSError, ValueError, user_credentials.SourceRefusal) as refusal:
        print(f'broker root unavailable: {refusal}', file=sys.stderr)
        return 2
    say(f'broker root: {shown(root)} ({origin})', details=True)
    attention = 0
    try:
        version, compatible = credential_broker.check_contract(str(root))
        say(f'broker contract: root {version} (compatible with {compatible}); '
            f'this release {credential_broker.BROKER_CONTRACT_VERSION}', details=True)
    except credential_broker.ContractRefusal as refusal:
        say(f'broker contract: REFUSED: {refusal}', error=True)
        attention += 1
    for fault in broker_custody.custody_faults(root, extra_instances=[str(Path(instance).resolve().parents[1])] if instance else ()):
        say(f'CUSTODY {fault}', error=True)
        attention += 1
    selected = args.config or os.environ.get('PROVIDER_CHECKS_CONFIG')
    # 06I: a typed --config or PROVIDER_CHECKS_CONFIG is taken as typed (never `~`-expanded), resolved once here.
    path = Path(os.path.realpath(selected)) if selected else config_root() / 'provider-checks.json'
    if selected or path.exists():
        try:
            accounts = accounts_at(path)
        except (OSError, ValueError) as failure:
            # Don't echo a configuration's content or provider diagnostics: only this tool's own reason.
            reason = (': ' + str(failure)) if isinstance(failure, ValueError) and not isinstance(failure, json.JSONDecodeError) else ''
            print('Configuration unavailable or invalid: ' + str(path) + broker_accounts.tilde_note(path) + reason
                  + '. See docs/PROVIDER-CHECKS.md; expected accounts with provider, label, optional home.'
                  # The fix is the run without the typed configuration: the default one if usable, else (an
                  # invalid default set aside first) the broker's sources.
                  + ' Fix: ' + usable_fix(args, instance, root), file=sys.stderr)
            return 2
        say(f'config: {shown(path)}', details=True)
        # 0J5 (review r1): a configuration never hides a broker login; each broker source it does not name is checked
        # too, once (a configured home is already its real path).
        named = {home for _, _, home, _ in accounts}
        found, skipped = discovered(root)
        unnamed = [one for one in found if os.path.realpath(one[2]) not in named]
        lines, stagings = skipped_lines(skipped, root)
        for line in lines:
            say(line, details=True)
        for line in stagings:
            say(line)
        if unnamed:
            say(f'{len(unnamed)} broker logins shown below are not in the configuration', details=True)
        accounts += unnamed
    else:
        accounts, skipped = discovered(root)
        lines, stagings = skipped_lines(skipped, root)
        for line in lines:
            say(line, details=True)
        for line in stagings:
            say(line)
        if not accounts:
            literal = broker_accounts.tilde_note(root)
            print(f'No config ({shown(path)}) and no broker sources under {root if literal else shown(root)}' + literal
                  + '. See docs/PROVIDER-CHECKS.md.'
                  # A literal `~` root is retried at Baton's default root, by its full path; any other root is
                  # given its first account, then the same run.
                  + (' Fix (the default root, by full path): ' + usable_fix(args, instance, broker_accounts.default_root(), typed_root=True)
                     if literal else ' Fix: ' + usable_fix(args, instance, root)), file=sys.stderr)
            return 2
        say(f'no config: discovered {len(accounts)} broker sources under {shown(root)}', details=True)
    # Job 043: a broker source is never checked live; an entry without a mode is
    # live only under `--live`; everything else reads the saved login only.
    accounts = [(provider, label, home, 'timing' if in_broker(home, root) else mode if mode is not None else ('live' if args.live else 'timing'))
                for provider, label, home, mode in sorted(accounts, key=lambda one: PROVIDER_ORDER.index(one[0]))]
    seconds = min(args.timeout, HTTP_TIMEOUT)
    failed = 0
    tables = {}      # provider -> [(login, row)]; the default report (0JD)
    def interrupted(_signal, _frame):
        raise KeyboardInterrupt
    def block(lines):
        """--details: each account is its own paragraph (owner 2026-12-28)."""
        if args.details:
            print('\n' + '\n  '.join(lines), flush=True)
    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        with tempfile.TemporaryDirectory(prefix='baton-provider-checks-') as cwd:
            for provider, label, home, mode in accounts:
                kind = ('broker login, read-only' if in_broker(home, root) else
                        'interactive home, read-only' if mode == 'timing' else 'interactive home, live check')
                lines = [f'[{provider}/{label}] source {shown(home)} ({kind})']
                account, broker, selector = login_account(provider, home, root, instance)
                if mode == 'timing':
                    state, line = account.login_words(selector=selector, broker=broker)
                    lines.append(line)
                    failed += state is not None
                    # A login that needs its fix is asked nothing more; a saved one says who it is and what is left.
                    if state is None:
                        read, row = account_lines(account, opener, seconds, usage=True, selector=selector)
                        lines += read
                    else:
                        row = table_row(UNDETERMINED)
                    tables.setdefault(provider, []).append((label, row, not in_broker(home, root)))
                    block(lines)
                    continue
                verdicts = []
                live_result = None
                passed = True
                for phase, command in zip(('login', 'live'), commands(provider)):
                    if not Path(home).is_dir():
                        verdict = 'missing-home'
                    else:
                        result = run(command, child_environment(provider, home), cwd, args.timeout)
                        verdict = classify(provider, phase, result)
                        if phase == 'live':
                            live_result = result
                    verdicts.append(f'{phase}: {verdict}')
                    passed = passed and verdict == 'ok'
                lines.append('; '.join(verdicts))
                if verdicts[0] in ('login: not-logged-in', 'login: authentication-error'):
                    # 06Q: the provider itself says this home is not logged in.
                    lines.append(account.login_fix(broker_accounts.REQUIRED, broker=False))
                # Read after the CLI ran: it owns this home's token and may just have refreshed it.
                read, row = account_lines(account, opener, seconds, usage=False)
                windows, observed, reason = live_usage(provider, home, cwd, args.timeout, live_result)
                lines += read + render_usage(windows, observed, reason)
                # A failed live check keeps the allowance it measured; its verdict is under --details.
                measured(row, {} if reason else windows, observed)
                failed += not passed
                tables.setdefault(provider, []).append((label, row, not in_broker(home, root)))
                block(lines)
    except KeyboardInterrupt:
        print('Interrupted; current check process group stopped.', file=sys.stderr)
        return 130
    finally:
        signal.signal(signal.SIGTERM, previous)
    if not args.details:
        # Owner 2026-12-28: a login name both an interactive home and a broker login carry is the home's `(home)`.
        sections = []
        for provider in (one for one in PROVIDER_ORDER if one in tables):
            names = collections.Counter(label for label, _, _ in tables[provider])
            sections.append('\n'.join(provider_table(provider, [(label + ' (home)' if home and names[label] > 1 else label, row)
                                                                 for label, row, home in tables[provider]])))
        print(('\n' if said else '') + '\n\n'.join(sections))
    # Custody and contract findings are said on stderr, each with its fix; they count in the exit code.
    print(f'\n{len(accounts)} accounts, {failed} failed, checked ' + readable_time(utc_time(time.time())))
    return 1 if failed or attention else 0


if __name__ == '__main__':
    raise SystemExit(main())
