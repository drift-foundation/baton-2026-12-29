"""Job 049: each provider account has exactly ONE refresh-capable login, in the broker root.

Several instances on one machine share one broker root and its accounts. A
second copy of an account's login anywhere else is a second refresher: the
first refresh on either side spends the token the other still holds, and the
provider revokes the family. This module finds such copies in a NARROW, FIXED
set of known locations and answers each with the copy's path and the exact fix.
It never crawls a home directory and never prints a credential value.

KNOWN LOCATIONS. The instances root is `~/baton-instances` (BATON_INSTANCES_ROOT
overrides it), resolved and validated once by `tools.instance_name`. Its
instance directories are its immediate, non-symlink subdirectories `I`; an
instance named explicitly (`--instance`) is added even when it lives elsewhere.
Each location under `I` is reached by that module's one walk (Job 061, review
r3 N3), so the scan follows nothing a recipe may not: a location behind the
retired `current` link or a link named like a timestamp is NOT read, and is
reported as its own fault instead of passing for clean. For each:

  registries   every `credential_sources` registry named by a worker of
               `I/instance/deployment.json`, and `I/config/credential-sources.json`
  loose copies `I/config/{auth.json,.credentials.json}` and
               `I/config/*/{auth.json,.credentials.json}`
  worker homes `<credential_home>/credentials/*/*` and
               `<provider_home_root>/*/*/{auth.json,.credentials.json}`, both named
               by the same deployment's workers

FAULTS.
  second root  a registry names a brokered source outside the shared root for
               an account the shared root also holds (same account directory
               name, same Codex account_id, or the same refresh token), or a
               registry names a plain (unbrokered) provider login file
  copy         a file in a loose-copy or worker-home location that can refresh
               (it carries a non-empty refresh token); access-only derivatives
               carry none and are never faults. Its fix is the guarded
               removal; a worker-home copy's waits until the attempt has
               ended, and a credential slot
               says whether its attempt is still live, from the manager's
               read-only `credential-state/<attempt>.json` lifecycle record
  not followed a known location that leads through a retired name, a link met
               in a loose-copy or worker-home location, a relative recorded
               path, or an instances root that is not valid; nothing behind it
               was read

06G. Every path a worker records (registry, credential home, provider home
root) and every login a registry names is reached by `tools.instance_name`'s
walk, so nothing behind a retired link is read. Below a loose-copy or
worker-home location nothing follows a link at all, by lstat: a login there
that is a symlink is reported, never read, and its fix removes the link, never
what it names. Every printed command quotes its operands, and every removal
runs only after a process search that found no user and only while the path is
still what was found (`instance_name.removal`). No credential value is printed.
"""

import json
import os
from pathlib import Path

try:
    from . import credential_broker, instance_name, user_credentials
except ImportError:                                        # run as a script
    import credential_broker
    import instance_name
    import user_credentials

__all__ = ["INSTANCES_ROOT_ENV", "Fault", "custody_faults", "instance_registries", "instances_root", "refresh_capable"]

INSTANCES_ROOT_ENV = "BATON_INSTANCES_ROOT"
DEFAULT_INSTANCES_ROOT = "~/baton-instances"
FILES = (".credentials.json", "auth.json")
MAX_BYTES = 1048576
RETIRED, LINK, LOGIN_LINK, ENTRY_LINK, RELATIVE = "retired", "link", "login link", "entry link", "relative"


class Fault:
    """One copy: where it is, what it is, and the command that removes it."""

    def __init__(self, path, kind, detail, fix):
        self.path, self.kind, self.detail, self.fix = str(path), kind, detail, fix

    def __str__(self):
        return f"{self.kind}: {self.path}: {self.detail}; fix: {self.fix}"


def instances_root():
    """The validated real instances root (`instance_name.instances_root`); raises its Refusal for one that is not."""
    return Path(instance_name.instances_root())


def _json(path):
    """A small JSON document read without following a final symlink; None when unreadable."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        raw = os.read(handle, MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(handle)
    if len(raw) > MAX_BYTES:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        return None


def _login_identity(document):
    """(provider, refresh token, account id) of a provider login document; refresh None when it cannot refresh."""
    if type(document) is not dict:
        return None
    oauth = document.get("claudeAiOauth")
    if type(oauth) is dict:
        token = oauth.get("refreshToken")
        return "claude", token if type(token) is str and token else None, None
    tokens = document.get("tokens")
    if type(tokens) is dict:
        token = tokens.get("refresh_token")
        account = tokens.get("account_id")
        return "codex", token if type(token) is str and token else None, account if type(account) is str and account else None
    return None


def refresh_capable(path):
    """The provider of a refresh-capable login at `path`, else None. Never returns a token."""
    identity = _login_identity(_json(path))
    return identity[0] if identity and identity[1] else None


def _entries(place):
    """(real subdirectories, regular files, links) of real directory `place`, by lstat; no link is followed."""
    try:
        with os.scandir(place) as found:
            found = sorted(found, key=lambda one: one.name)
    except OSError:
        return [], [], []
    return ([one.path for one in found if one.is_dir(follow_symlinks=False)],
            [one.path for one in found if one.is_file(follow_symlinks=False)], [one.path for one in found if one.is_symlink()])


def _recorded(path, unfollowed, held=()):
    """06G: THE ONE RULE for a path a record names (a worker's registry or home, a registry's login, a deployment):
    its directory is reached by `instance_name`'s walk, which follows no retired link anywhere and, r2, no link at
    all inside a `held` instance directory (an aliased root or a project's name link outside them is followed);
    its last component is not followed here. None, noted in `unfollowed`, when it is relative or not reached."""
    if not os.path.isabs(path):
        unfollowed[path] = RELATIVE
        return None
    if path.rstrip("/") == "":
        return "/"
    folder, met, why = instance_name.recorded(os.path.dirname(path.rstrip("/")), held)
    if folder is None:
        unfollowed[met] = RETIRED if why == "retired" else LINK
        return None
    return os.path.join(folder, os.path.basename(path.rstrip("/")))


def _directory(path, unfollowed, held=()):
    """The real directory a record names (its last component a real directory too, never a link), else None."""
    place = _recorded(path, unfollowed, held)
    if place is not None and instance_name._is_link(place):
        unfollowed[place] = LINK
        return None
    return place if place is not None and instance_name._is_dir(place) else None


def _file(path, unfollowed, held=(), registry=None, kept=False):
    """The regular file a record names, by `_recorded`, else None. A symlink there is never followed: inside a held
    instance directory it is noted as a login link; a login a `registry` names is noted with that registry (r2).
    `kept` (r3): a configured destination keeps its identity whatever is there, a file not yet written included."""
    place = _recorded(path, unfollowed, held)
    if place is not None and instance_name._is_link(place):
        if instance_name.within(place, held):
            unfollowed[place] = LOGIN_LINK
        elif registry is not None:
            unfollowed[place] = (ENTRY_LINK, registry)
        return None
    return place if place is not None and (kept or instance_name._is_file(place)) else None


def _logins(base, levels, unfollowed):
    """06G: the regular files below real directory `base`, one level at a time by lstat: each level a fixed name or
    None for every entry. Nothing is followed: a link at a fixed name or at the login level, a login file that is a
    symlink included, is noted; a link among the other entries of an any-name level is passed over (r1 concern)."""
    places = [base]
    for depth, name in enumerate(levels):
        last, found = depth == len(levels) - 1, []
        for place in places:
            if name is None:
                dirs, files, links = _entries(place)
                for one in links if last else ():           # a link among other entries is no login location
                    unfollowed[one] = LOGIN_LINK
                found.extend(files if last else dirs)
                continue
            here = os.path.join(place, name)
            if instance_name._is_link(here):
                unfollowed[here] = LOGIN_LINK if last else LINK
            elif (instance_name._is_file if last else instance_name._is_dir)(here):
                found.append(here)
        places = found
    return places


def _deployment_of(instance_dir, unfollowed, held):
    # 04S: a release team's destination holds its deployment directly
    # (`I/deployment.json`); an installation under `I/instance/` is read first.
    for parts in (("instance", "deployment.json"), ("deployment.json",)):
        place = _file(os.path.join(instance_dir, *parts), unfollowed, held)
        if place is None:
            continue
        document = _json(place)
        if type(document) is dict:
            # Rule B (Job 0EI slice 6): its places inside the instance are stored relative to it.
            from baton_v12 import instance_paths
            return instance_paths.loaded(document, os.path.dirname(place))
    return None


def _workers(deployment):
    workers = deployment.get("workers") if deployment else None
    return [one.get("deployment") for one in workers or () if type(one) is dict and type(one.get("deployment")) is dict]


class NotFollowed(ValueError):
    """06G r1: a registry an instance names that is reached only through a retired name; nothing there was read.
    Its text is the scan's own not-followed fault for each (one builder, `_unfollowed_faults`)."""


def instance_registries(instance_json, *, published=None):
    """The credential-source registries named by one instance's deployment (via its instance.json), each by its
    real path. 06G r1: the deployment and every registry are reached by `_recorded`; one behind a retired name
    raises NotFollowed instead of being read. PUBLISHED (Job 0DY S4b): where an unpublished `instance_json` will be;
    its directory is the instance's."""
    document, unfollowed = _json(instance_json), {}
    home = instance_name.real_directory(os.path.dirname(os.path.join(os.getcwd(), published or instance_json))) or ""
    held = (os.path.dirname(home) if os.path.basename(home) == instance_name.HOME else home,) if home else ()
    place = _file(document["deployment"], unfollowed, held) if type(document) is dict and type(document.get("deployment")) is str else None
    deployment = _json(place) if place is not None else None
    if type(deployment) is dict:                            # Rule B (Job 0EI slice 6): places relative to the instance
        from baton_v12 import instance_paths
        deployment = instance_paths.loaded(deployment, os.path.dirname(place))
    found = _worker_registries(_workers(deployment if type(deployment) is dict else None), unfollowed, held)
    if unfollowed:
        raise NotFollowed("; ".join(str(fault) for fault in _unfollowed_faults(unfollowed)))
    return sorted(found)


def _worker_registries(workers, unfollowed, held=()):
    """The real paths of the registries `workers` name, each by `_file` (06G r1, r2: the one rule); r3: a named
    registry is kept whether or not it exists yet, so `account add` writes to it, never to the default."""
    found = {_file(one["credential_sources"], unfollowed, held, kept=True) for one in workers if type(one.get("credential_sources")) is str}
    found.discard(None)
    return found


def _instance_dirs(root, extra, unfollowed):
    """The real instance directories: the immediate real subdirectories of real `root` (None: none), by lstat, and
    each `extra` one by its real path. 061 N3: neither is reached through a retired link."""
    found = _entries(root)[0] if root else []
    for one in extra:
        real = instance_name.real_directory(os.path.join(os.getcwd(), one)) if one else None
        if one and real is None:
            unfollowed[str(one)] = RETIRED
        elif one and real not in found:
            found.append(real)
    return found


def _locations(instance_dir, unfollowed, held):
    """(registries, copy candidates, worker homes) of one instance directory; fixed levels only, no link followed
    inside the `held` instance directories."""
    deployment = _deployment_of(instance_dir, unfollowed, held)
    workers = _workers(deployment)
    registries = _worker_registries(workers, unfollowed, held)
    config = _directory(os.path.join(instance_dir, "config"), unfollowed, held)     # r2: the same rule as a record
    candidates = []
    homes = {}
    if config is not None:
        registries.update(_logins(config, ("credential-sources.json",), unfollowed))
        for name in FILES:
            candidates.extend(_logins(config, (name,), unfollowed))
        # 06G: a real directory is scanned whatever its name; a link to a directory, or to anything that leads
        # through a retired name, is reported and nothing behind it is read, so no fix names what it leads to.
        below, _, links = _entries(config)
        for one in below:
            for name in FILES:
                candidates.extend(_logins(one, (name,), unfollowed))
        for one in links:
            if os.path.basename(one) in FILES:              # r1 C-d: a login link, noted above, is never looked behind
                continue
            place, met = instance_name.inside(config, (os.path.basename(one),))
            if place is None:
                unfollowed[met] = RETIRED
            elif instance_name._is_dir(place):
                unfollowed[one] = LINK
    for worker in workers:
        home = _directory(worker["credential_home"], unfollowed, held) if type(worker.get("credential_home")) is str else None
        if home is not None:
            for one in _logins(home, ("credentials", None, None), unfollowed):
                candidates.append(one)
                homes[one] = ("slot", home)
        root = _directory(worker["provider_home_root"], unfollowed, held) if type(worker.get("provider_home_root")) is str else None
        if root is not None:
            for name in FILES:
                for one in _logins(root, (None, None, name), unfollowed):
                    candidates.append(one)
                    homes[one] = ("home", None)
    return sorted(registries), sorted(set(candidates)), homes


def _slot_live(path, credential_home):
    """Whether a credential slot's attempt still holds its delivery, read-only.

    The manager keeps `<credential_home>/credential-state/<attempt>.json` from
    materialization until proved teardown, with `lifecycle_state` live or
    adopted while the attempt holds the delivery. Only that one small JSON
    document is read; no store is opened. None when it cannot be told.
    """
    attempt = os.path.basename(os.path.dirname(path))
    if not instance_name._is_dir(os.path.join(credential_home, "credential-state")):
        return None if os.path.lexists(os.path.join(credential_home, "credential-state")) else False
    record = os.path.join(credential_home, "credential-state", attempt + ".json")
    if not os.path.lexists(record):
        return False
    document = _json(record)
    state = document.get("lifecycle_state") if type(document) is dict else None
    if state in ("live", "adopted"):
        return True
    return False if state == "torn-down" else None


def _shared_accounts(root):
    """Per account directory of the shared root: its name, refresh token and Codex account id."""
    accounts = {}
    for entry in (Path(one) for one in _entries(root)[0]):
        if not entry.name.startswith(credential_broker.ACCOUNT_PREFIXES):
            continue
        for name in FILES:
            identity = _login_identity(_json(entry / name))
            if identity:
                accounts[entry.name] = identity
    return accounts


def _registry_entries(place):
    document = _json(place)
    sources = document.get("sources") if type(document) is dict else None
    return [one for one in sources or () if type(one) is dict and type(one.get("path")) is str]


def _same_account(name, identity, accounts):
    if name in accounts:
        return name
    if identity:
        for account, (provider, token, account_id) in accounts.items():
            if identity[0] == provider and ((identity[1] and identity[1] == token) or (identity[2] and identity[2] == account_id)):
                return account
    return None


def custody_faults(root, *, instances=None, extra_instances=()):
    """Every second copy of a shared-root account found in the known locations (see the module text)."""
    root = os.path.realpath(str(root))                  # 06I: never `~`-expanded; callers pass a full root
    accounts = _shared_accounts(root)
    faults, seen, unfollowed = [], set(), {}
    try:
        homes_root = str(instances_root()) if instances is None else instance_name.real_directory(os.path.join(os.getcwd(), str(instances)))
        if homes_root is None:
            unfollowed[str(instances)] = RETIRED
    except instance_name.Refusal as refusal:
        homes_root = None
        faults.append(Fault(os.environ.get(INSTANCES_ROOT_ENV) or DEFAULT_INSTANCES_ROOT, "not followed",
                            refusal.why + " Its instances were NOT scanned",
                            "; ".join(text + ": " + line for text, line in refusal.printed())))
    inside_root = root.rstrip("/") + "/"
    held = tuple(_instance_dirs(homes_root, extra_instances, unfollowed))
    for instance_dir in held:
        registries, candidates, homes = _locations(instance_dir, unfollowed, held)
        for registry in registries:
            for entry in _registry_entries(registry):
                path = _file(entry["path"], unfollowed, held, registry)
                if path is None or path.startswith(inside_root) or path in seen:      # r1 C-b: no realpath of the login
                    continue
                identity = _login_identity(_json(path))
                brokered = entry.get("format") in credential_broker.BROKER_FORMATS
                account = _same_account(os.path.basename(os.path.dirname(path)), identity, accounts) if brokered else None
                if brokered and account:
                    seen.add(path)
                    target = os.path.join(root, account, os.path.basename(path))
                    faults.append(Fault(path, "second root",
                                        f"registry {registry} names account {account} outside the shared broker "
                                        f"root {root}, so it has two refreshers",
                                        f"in {registry} set \"broker_root\": {json.dumps(root)} and \"path\": "
                                        f"{json.dumps(target)}, then {instance_name.removal(path, 'file')}"))
                elif not brokered and os.path.basename(path) in FILES and identity and identity[1]:
                    seen.add(path)
                    label = os.path.basename(os.path.dirname(path))
                    account = label if label.startswith(identity[0] + "-") else f"{identity[0]}-{label.lstrip('.') or 'account'}"
                    from tools import command_errors
                    add = command_errors.shown(["account", "add", account, "--instance", "<instance.json>", "--request-id", "<new-uuid>"])
                    faults.append(Fault(path, "second root",
                                        f"registry {registry} names a refresh-capable {identity[0]} login as a "
                                        f"plain source, so its workers can refresh it",
                                        f"remove that entry from {registry} and {instance_name.removal(path, 'file')}; "
                                        f"then, to log it in under {root} and register it brokered: {add}"))
        for candidate in candidates:                        # each a regular file reached by real directories only
            if candidate.startswith(inside_root) or candidate in seen:
                continue
            provider = refresh_capable(candidate)
            if provider:
                seen.add(candidate)
                detail = (f"a refresh-capable {provider} login inside instance {instance_dir}; only the "
                          f"broker root {root} may hold one")
                fix = instance_name.removal(candidate, "file")
                where = homes.get(candidate)
                if where:
                    live = _slot_live(candidate, where[1]) if where[0] == "slot" else None
                    detail += ("; its attempt is STILL LIVE (credential lifecycle open)" if live
                               else "; its attempt has ended (no open credential lifecycle)" if live is False
                               else "; whether its attempt has ended is not recorded here")
                    fix = "after the attempt has ended, " + fix
                faults.append(Fault(candidate, "copy", detail, fix))
    faults.extend(_unfollowed_faults(unfollowed))
    return faults


def _unfollowed_faults(unfollowed):
    """The not-followed fault of each noted path, its removal guarded by `instance_name.removal`."""
    faults = []
    for met, why in sorted(unfollowed.items()):
        # 061 N3: NOT FOLLOWED AND NOT CLEAN. What is behind it was not read, so it is not reported as free of
        # copies; the installation there is scanned at its real directory. 06G: every removal is guarded.
        if type(why) is tuple:                              # (ENTRY_LINK, the registry naming it): no rm from here
            faults.append(Fault(met, "not followed", f"registry {why[1]} names this login, which is a symlink; nothing "
                                "follows a login symlink (06G) and the registry's reader refuses one, so what it names "
                                "was NOT read", f"in {why[1]} name the login file itself, or remove that entry"))
            continue
        if why == RELATIVE:
            faults.append(Fault(met, "not followed", "a deployment records this path relative to no directory, so "
                                "nothing was read there", "record it as a full path and run the check again"))
            continue
        kind = "file link" if why == LOGIN_LINK else "directory link"
        faults.append(Fault(met, "not followed", (
            "this known location leads through a retired name (`current` or a timestamp), which nothing follows "
            "(061), so what is behind it was NOT scanned for copies" if why == RETIRED else
            "a link in a known login location; nothing follows a link there (06G), so what it names was NOT read "
            "or scanned for copies, and that is never removed from here"),
            "once nothing uses this path, remove it (only while it is still a link): " + instance_name.removal(met, kind)))
    return faults
