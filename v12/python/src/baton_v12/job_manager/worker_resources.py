"""CPU and RAM caps, independent of invocation time and RAM-plus-swap."""
from ..contracts import ContractRefusal
from ..worker_manager import boundaries
# 09H: the cap arithmetic lives once in the dependency-free `worker_caps` (08V: the status readers import no manager).
from ..worker_caps import DEFAULT, GENERATION_3, LEGACY, MEMBERS, admitted, defaults, text  # noqa: F401
from ..worker_caps import invalid, over_defaults, phase_request as _phase_request
# 084C3: A PHASE IS ANY STAGE KEY (owner 2026-12-21, no phase is special). A request or a launch names the key of a
# template's stage, or of an operation (publication, integration, research), each spelled as a template stage id; a
# key outside the Job's template is refused where the template is known (`templates.resolve`). At most one entry per
# stage of the largest template, plus those operations.
MAX_PHASES = 16


def phase(value, what="a phase resource cap's stage key"):
    """One stage key a resource cap or a launch names: a template stage id's spelling, nothing closed."""
    from . import templates
    return templates._slug(value, what)


def caps(value, *, partial=False):
    held = boundaries.document(value, "worker resource caps", **{"optional" if partial else "required": MEMBERS})
    bad = invalid(held)
    if bad is not None:
        raise ContractRefusal("integrity", "schema", f"{bad[0]} must be a positive bounded integer (minimum {bad[1]})")
    return dict(held)


# 099 (Drift 2026-12-22, owner: a team sets its own worker caps): THE ONE PARSER of the caps an owner types, shared by
# `pool add-worker` and `pool set-resources`. --cpus is a decimal CPU count (Docker's `--cpus`) held as integer
# millicpus; --memory a byte count with an optional binary unit (Docker's `--memory`: 8G is 8 GiB). Exact: a value
# finer than a millicpu or a fraction of a byte refuses rather than rounds.
_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


def cpus_millis(text):
    import re
    found = re.fullmatch(r"([0-9]{1,7})(?:\.([0-9]{1,3}))?", str(text).strip())
    if found is None:
        raise ContractRefusal("integrity", "schema", f"--cpus is a CPU count such as 2, 1.5 or 0.25 (at most three "
                                                     f"decimals); this is {text!r}")
    return int(found.group(1)) * 1000 + int((found.group(2) or "").ljust(3, "0"))


def memory_bytes(text):
    import re
    found = re.fullmatch(r"([0-9]{1,16})\s*([bkmgt]?)(?:i?b)?", str(text).strip().lower())
    if found is None:
        raise ContractRefusal("integrity", "schema", f"--memory is a size such as 8G, 512M or a byte count (units "
                                                     f"K, M, G, T are binary: 8G is 8 GiB); this is {text!r}")
    return int(found.group(1)) * _UNITS[found.group(2)]


def parsed(cpus=None, memory=None, base=None):
    """`base` (default `DEFAULT`) with the members an owner named replaced, validated by `caps`."""
    held = dict(caps(DEFAULT if base is None else base))
    if cpus is not None:
        held["cpu_millis"] = cpus_millis(cpus)
    if memory is not None:
        held["memory_bytes"] = memory_bytes(memory)
    return caps(held)


# 0DM: the key of an owner's caps that names every phase (a --cpus / --memory word without PHASE=).
EVERY = "*"
_FLAGS = (("--cpus", "cpu_millis"), ("--memory", "memory_bytes"))


def asked(cpus=(), memory=()):
    """0DM (owner 2026-12-26): THE ONE READER of the caps an owner types on `job schedule`, `job create --schedule`
    and `job set-resources`: each repeatable --cpus / --memory word is `[PHASE=]VALUE`, every VALUE read and checked
    by the one parser (`parsed`). `{EVERY or phase: partial caps}`, each flag naming a key at most once."""
    held = {}
    for (flag, member), words in zip(_FLAGS, (cpus, memory)):
        for word in words or ():
            named, separated, value = str(word).rpartition("=")
            key = phase(named, f"{flag}'s phase") if separated else EVERY
            if member in held.get(key, {}):
                raise ContractRefusal("refused", "precondition", f"{flag} names "
                                      + ("every phase" if key == EVERY else "phase " + key) + " twice; give it once")
            held.setdefault(key, {})[member] = parsed(**{flag[2:]: value})[member]
    return held


def resolved(held, kinds):
    """0DM: owner caps HELD (`asked`'s shape) as each phase of KINDS asks for them, member by member: the every-phase
    value, then the phase's own. A phase outside KINDS refuses naming them. {phase: partial caps}."""
    unknown = sorted(set(held) - {EVERY} - set(kinds))
    if unknown:
        raise ContractRefusal("refused", "precondition", "--cpus/--memory name " + ", ".join(unknown) + ": this Job's "
                              "phases are " + ", ".join(kinds) + "; name one of them, or omit the phase for all of them")
    answer = {kind: dict(held.get(EVERY, {}), **held.get(kind, {})) for kind in kinds}
    return {kind: entry for kind, entry in answer.items() if entry}


def phase_requests(cpus=(), memory=(), kinds=()):
    """The per-phase request the words ask for over the Job's stage keys KINDS (`resolved(asked(...))`)."""
    return resolved(asked(cpus, memory), kinds)


def cpus_word(millis):
    """A CPU count as an owner types it (`--cpus`): 2000 -> `2`, 1500 -> `1.5`."""
    return str(millis / 1000).removesuffix(".0")


def requests(value):
    held = boundaries.document(value, "phase resource caps")
    if len(held) > MAX_PHASES:
        raise ContractRefusal("integrity", "limit", f"phase resource caps name at most {MAX_PHASES} stages")
    return {phase(kind): caps(entry, partial=True) for kind, entry in held.items()}


def merged(request, generation):
    """THE ONE MERGE (`worker_caps.over_defaults`) of a phase's request, checked by `caps`, over its generation's
    defaults."""
    return over_defaults(caps({} if request is None else request, partial=True), generation)


def of_worker(worker):
    """099: a configured worker's OWN caps (its deployment's `resource_bounds`; `DEFAULT` for a deployment recording
    none): the ceiling a Job's phase on it runs within. The one reader, for creation and the pool commands alike."""
    return caps(worker["deployment"].get("resource_bounds", DEFAULT))


def lane_entry(worker):
    """0DQ: one entry of a phase's lane -- the worker's own caps (`of_worker`) with its `worker_id`, so a remedy names a
    real worker. `bound_of` reads the caps back."""
    return dict(of_worker(worker), worker_id=worker["worker_id"])


def bound_of(entry):
    """0DQ: the caps of a lane entry (`lane_entry`, or bare caps)."""
    return caps({key: entry[key] for key in MEMBERS})


class CeilingRefusal(ContractRefusal):
    """0DQ: `resolve`'s refusal of caps above its ceiling, carrying the phase's EFFECTIVE request (`asked`, its template's
    caps with the Job's over its generation's defaults) and the `phase` named, so a caller holding the lane's real workers
    re-asks the one cap check (`creation.fit_one_worker`) with exactly that request to name them."""


def resolve(request=None, ceiling=None, *, generation=3, phase=None):
    fallback = defaults(generation)
    bound = caps(ceiling) if ceiling is not None else fallback
    effective = merged(request, generation)
    for key in MEMBERS:
        if effective[key] > bound[key]:
            # 0DM: with its exits (raise a worker's caps, or ask for less), as every refusal names its fix. BOUND may
            # be a lane's ceiling, no real worker's caps: the raise names only the members above it (no worker has
            # more of those, so it lowers none) and claims no worker's current caps.
            from .. import command_line, exits
            from . import job_words
            above = {name: effective[name] for name in MEMBERS if effective[name] > bound[name]}
            refused = CeilingRefusal("integrity", "limit", f"worker {key} exceeds profile ceiling {bound[key]}")
            refused.asked, refused.phase = effective, phase
            raise exits.attach(refused, job_words.caps_exits(above, command_line.instance()))
    return effective


def lane_ceiling(bounds):
    """02O: THE LANE'S CEILING over its eligible workers' own caps `bounds`: the most any one admits, member by member.
    It bounds what a Job may REQUEST (a launch's `resource_bounds`); it is never applied to a worker."""
    return {key: max(bound[key] for bound in bounds) for key in MEMBERS}


def fits(request, ceiling):
    """02O / 0DM: whether ONE worker's own caps `ceiling` hold a phase's `request` (`resolve` does not refuse)."""
    try:
        resolve(request, bound_of(ceiling))
    except ContractRefusal:
        return False
    return True


def for_execution(limits, kind, ceiling=None):
    if limits is None:
        return resolve(ceiling=ceiling)
    requested, generation = _phase_request(limits, kind)
    return resolve(requested, ceiling, generation=generation)
