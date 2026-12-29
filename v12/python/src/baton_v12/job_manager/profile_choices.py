"""Explicit role eligibility (DESIGN SCH-3a, DB-9 item 1, rule B).

A stage's eligibility names WORKERS, never a profile: an owner's explicit pin (`--<kind>-profile`) is frozen as the
worker ids that carried the named profiles (`worker_ids` of each eligible profile), and a stage with no pin is held
only to its requirements (lane, independence, diversity, tier). A profile name and digest are content-derived
(`content_named`) and stay provenance: the worker's CURRENT profile is read at reservation (`served`).

A resolution frozen by an earlier build (eligible profiles without worker ids) is kept verbatim; its logical
eligibility is recorded beside it once (`record_legacy`, a `stage.eligibility` act per stage) and read back
(`eligibility`)."""
import json

from ..contracts import ContractRefusal
from ..worker_manager import boundaries

MEMBERS = ("eligible_profiles", "provider_diversity", "resource_bounds")
ELIGIBILITY_KIND = "stage.eligibility"
SCHEMA = "baton.v12.stage-eligibility/1"
# `provider_policy.content_named`: the provider prefix, a dash and the 64 hex digits of the profile's digest.


def own(value):
    answer = {}
    if "resource_bounds" in value:
        from .worker_resources import caps
        answer["resource_bounds"] = caps(value["resource_bounds"])
    if "eligible_profiles" in value:
        entries = value["eligible_profiles"]
        if type(entries) is not list or not entries:
            raise ContractRefusal("integrity", "schema", "eligible_profiles must be nonempty")
        profiles = []
        for entry in entries:
            entry = boundaries.document(entry, "eligible profile", required=("profile_name", "profile_digest"),
                                        optional=("worker_ids",))
            held = {key: boundaries.text(entry[key], key) for key in ("profile_name", "profile_digest")}
            if "worker_ids" in entry:
                held["worker_ids"] = _worker_ids(entry["worker_ids"])
            profiles.append(held)
        if len({(p["profile_name"], p["profile_digest"]) for p in profiles}) != len(profiles):
            raise ContractRefusal("integrity", "schema", "duplicate eligible profile")
        if len({"worker_ids" in p for p in profiles}) != 1:
            raise ContractRefusal("integrity", "schema", "a pin names the workers of every eligible profile or of none")
        answer["eligible_profiles"] = sorted(profiles, key=lambda p: (p["profile_name"], p["profile_digest"]))
    if "provider_diversity" in value:
        if value["provider_diversity"] not in ("preferred", "required"):
            raise ContractRefusal("integrity", "schema", "provider_diversity must be preferred or required")
        answer["provider_diversity"] = value["provider_diversity"]
    return answer


def _worker_ids(value):
    if type(value) is not list or not value:
        raise ContractRefusal("integrity", "schema", "a pinned profile names a nonempty list of worker ids")
    ids = [boundaries.identity(one, "a pinned worker id") for one in value]
    if len(set(ids)) != len(ids):
        raise ContractRefusal("integrity", "schema", "a pinned profile names each worker once")
    return sorted(ids)


def pinned(records, key, choices):
    """THE ONE RULE of which stages an owner's profile CHOICES (`{stage key: [profile name]}`, a creation request's
    `eligible_profiles`) pin: the stage keyed KEY among the Run's frozen RECORDS when its key, or the key of a stage
    sharing its binding (`scheduler.run_slots`: design and implementation share the producer's), is chosen."""
    from . import cost_tier, scheduler, stage_roles
    if key in choices:
        return True
    record = stage_roles.stage_of(records, key)
    if record is None:
        return False
    return any(each["key"] in choices for each in scheduler.run_slots(records).get(cost_tier.slot(record), []))


def pinned_profiles(found, chosen):
    """The eligible profiles a creation freezes for one stage of its lane FOUND (`{worker_id, deployment}`): each
    profile with the ids of the workers carrying it when CHOSEN (the owner's pin), else none (requirements only)."""
    if not chosen:
        return None
    held = {}
    for one in found:
        key = (one["deployment"]["profile_name"], one["deployment"]["profile_digest"])
        held.setdefault(key, []).append(one["worker_id"])
    return [dict(profile_name=name, profile_digest=value, worker_ids=sorted(ids))
            for (name, value), ids in sorted(held.items())]


def eligibility(store, stage):
    """The logical eligibility of one stage (a stage row, or a frozen record with `job_id` and `kind`): `{}` (its
    requirements), `{"workers": [id]}` (an explicit pin) or `{"relaxed": [provider], "profiles": [name]}` (a pin no
    record maps, owner R1: any worker of those providers, any worker when none is known). STORE may be None for a
    record that carries its own answer."""
    entries = stage.get("eligible_profiles")
    if not entries:
        return {}
    if "worker_ids" in entries[0]:
        return {"workers": sorted({one for entry in entries for one in entry["worker_ids"]})}
    if store is None or not stage.get("job_id"):
        return {}
    held = _recorded(store, stage["job_id"], stage["kind"])
    return held if held is not None else _legacy(store, stage["job_id"], stage["kind"], entries)


def _recorded(store, job_id, kind):
    from .documents import stage_id
    held = store.operation_record(ELIGIBILITY_KIND + ":" + stage_id(job_id, kind))
    return None if held is None else json.loads(held["result"])["eligibility"]


def admits(held, worker_id, provider):
    """Whether the eligibility HELD (`eligibility`) admits the worker WORKER_ID running PROVIDER."""
    if "workers" in held:
        return worker_id in held["workers"]
    if "relaxed" in held:
        return not held["relaxed"] or provider in held["relaxed"]
    return True


def described(held):
    """The eligibility HELD in words for a refusal or a status line, or None for requirements only."""
    if "workers" in held:
        return "its pin to worker(s) " + ", ".join(held["workers"])
    if "relaxed" in held:
        return ("its pin to profile(s) " + ", ".join(held["profiles"]) + ", which no record maps to a worker, relaxed to "
                + ("provider(s) " + ", ".join(held["relaxed"]) + " workers" if held["relaxed"] else "any worker"))
    return None


def unmet(slot, helds, lane, *, cause_limit=None, advice_limit=None):
    """`(cause, advice)` of a Run's slot SLOT (`cost_tier.slot`) whose pins HELDS (`eligibility`, each nonempty) no
    worker of the pool meets: the one text the scheduler's decision and a successor's up-front refusal give -- the slot
    and its pins, never independence; what to add back is what they name (`admits`), so no other added worker helps.
    0GK: a cause longer than CAUSE_LIMIT names its pinned workers by count and its relaxed pins by their providers; an
    advice longer than ADVICE_LIMIT names a sample of its workers and their count (one printable line each)."""
    cause = f"the {slot} slot is held to " + " and ".join(described(one) for one in helds) + " and no worker in the pool meets it"
    if cause_limit is not None and len(cause) > cause_limit:
        named, providers = _pinned(helds)
        held = ([f"its pins to {len(named)} worker(s)"] if named else []) + (
            [f"its pins relaxed to " + (f"provider(s) {', '.join(providers)} workers" if providers else "any worker")]
            if any("relaxed" in one for one in helds) else [])
        cause = f"the {slot} slot is held to " + " and ".join(held) + " and no worker in the pool meets it"
    return cause, restore(helds, lane, limit=advice_limit)


def _pinned(helds):
    """The workers and the relaxed providers pins HELDS (`eligibility`) name, each sorted once."""
    return (sorted({one for held in helds for one in held.get("workers", ())}),
            sorted({one for held in helds for one in held.get("relaxed") or ()}))


def restore(helds, lane, *, limit=None):
    """The worker to add for a lane LANE whose pins HELDS (`eligibility`; none: requirements only) no pool worker
    meets: one they name, one of their providers, else any. 0GK: longer than LIMIT, a sample of the named workers
    and their count."""
    from ..contracts.errors import sample_of
    named, providers = _pinned(helds)
    shown = ", ".join(named)
    if limit is not None and len(shown) > limit // 2:
        shown = f"{len(named)}: {sample_of(named)}"
    return (f"add back the {lane} worker(s) its pin names ({shown}) with pool add-worker" if named else
            f"add a {lane} worker running provider(s) {', '.join(providers)} with pool add-worker" if providers else
            f"add a {lane} worker with pool add-worker")


def served(stage, worker):
    """STAGE as WORKER (`profile_name`, `profile_digest`) serves it: the worker's current profile, read at reservation
    (rule B: provenance, never compared to select a worker)."""
    return dict(stage, profile_name=worker["profile_name"], profile_digest=worker["profile_digest"])


def _legacy(store, job_id, kind, entries, switches=(), remaps=None):
    """The logical eligibility of a stage an earlier build froze with ENTRIES and no worker ids (SCH-3a rule B note,
    DB-9 item 7), computed once and recorded (`record_legacy`); nothing is recomputed from a later pool. A successor
    Run keeps what its predecessor's stage recorded. Otherwise requirements, unless the creation request behind the Run
    named this very stage kind in `eligible_profiles` (decision 2a). A pin maps, in order of precedence (owner
    delegation 2026-12-27, the legacy eligibility rule), to:
      1. its creation snapshot's workers (`worker_bounds`, the set recorded when the Job was created): authoritative;
      2. else the workers an explicit image-upgrade remap of its stage names (`legacy_remaps`: the stored
         generations' and REMAPS, the configuration's own an activation is handed);
      3. else EVERY worker that carried a pinned profile at the stage's serving moment. A reserved stage: its
         reservations' pool generations (`scheduler.allocation_rows`), by their composition (`scheduler.pool_workers`),
         the exact record of that moment. Never reserved: each worker that was a member of the pool and held a pinned
         profile at its Run's submission (`_carriers_at`), read from its records ordered by recorded time -- each
         activated generation's composition and each image switch its receipts record (SWITCHES, `worker_image_upgrade.profile_switches`: receipts from
         0F3 on; earlier ones record none). Anything recorded after the moment -- acquiring, leaving, re-acquiring --
         never changes the set, so a later acquirer never counts.
    A pin none maps relaxes to the providers its content-named profiles name (owner R1). Reads only rows, so a
    detached status snapshot derives it too."""
    from . import creation, creation_requests, job_control, scheduler, stage_roles
    from .documents import stage_id
    from ..provider_policy import content_prefix
    lineage = job_control.run_lineage_in(store._connection, job_id)
    for one in lineage[1:]:
        held = _recorded(store, one, kind)
        if held is not None:
            return held
    origin = retained = None
    for one in lineage:
        origin = stage_roles.origin_job(store, one) or one
        retained = creation_requests.retained_request(store, origin)
        if retained is not None:
            break
    if retained is None or kind not in (retained["request"].get("eligible_profiles") or {}):
        return {}
    profiles = {(one["profile_name"], one["profile_digest"]) for one in entries}
    stages = [stage_id(one, kind) for one in lineage]
    ids = {one["worker_id"] for one in ((creation._snapshot_derived(store, origin) or {}).get(
        creation.WORKER_BOUNDS_MEMBER) or {}).get(kind) or () if type(one) is dict and "worker_id" in one}
    if not ids:
        for key, change in legacy_remaps(store, remaps):
            if key in stages and (change.get("original_name"), change.get("original_digest")) in profiles:
                ids.update(change["worker_ids"])
    if not ids:
        served = {row["generation"] for one in stages for row in scheduler.allocation_rows(store, one)}
        for generation in served:
            ids.update(row["worker_id"] for row in scheduler.pool_workers(store, generation)
                       if (row["profile_name"], row["profile_digest"]) in profiles)
        if not served:
            submitted = _submitted_at(store, lineage[-1])
            ids = _carriers_at(store, switches, submitted, profiles)
    if ids:
        return {"workers": sorted(ids)}
    return {"relaxed": sorted({one for name, _ in profiles if (one := content_prefix(name)) is not None}),
            "profiles": sorted(name for name, _ in profiles)}


def legacy_remaps(store, remaps=None):
    """0FD: (stage id, remap) of every image-upgrade remap (`stage_image_upgrades`) an earlier build recorded -- each
    stored pool generation's, then REMAPS, the configuration's own (an activation's document; no generation keeps it
    now) -- each remap's workers as `worker_ids`. Read only as legacy evidence (`_legacy`, step 2); a malformed entry
    is no evidence, and so is one naming both selectors or neither (`worker_id`, `worker_ids`: exactly one, as the
    earlier builds required)."""
    from ..records import read_rows
    held = [json.loads(row["document"]).get("stage_image_upgrades")
            for row in read_rows(store._connection, "pool_generations", columns=("document",), order=("generation",))]
    for entries in held + [remaps]:
        for key, change in (entries.items() if type(entries) is dict else ()):
            if type(change) is not dict or ("worker_id" in change) == ("worker_ids" in change):
                continue
            ids = change.get("worker_ids", [change.get("worker_id")])
            if type(ids) is list and ids and all(type(one) is str for one in ids):
                yield key, dict(change, worker_ids=ids)


def _submitted_at(store, job_id):
    """When Run JOB_ID was submitted (its submission's recorded time)."""
    from . import submission
    return submission.submission_of(store, submission.job_of(store, job_id)["submission_id"])["recorded_at"]


def _profile_histories(store, switches):
    """{worker id: its recorded history}, each entry (recorded time, order, member, profile before, profile after),
    sorted by recorded time: every activated pool generation, for every worker any record names (member: whether its
    composition, `scheduler.pool_workers`, holds the worker; its profile there, else None), and every image switch
    SWITCHES name ((recorded time, worker id, old profile, new profile), `worker_image_upgrade.profile_switches`; a
    switched worker is configured). At one instant a switch sorts before an activation (a switch happens on a stopped
    instance; its start activates). Answers the histories and the first generation's members."""
    from . import scheduler
    from ..records import read_rows
    generations = [(row["activated_at"], {one["worker_id"]: (one["profile_name"], one["profile_digest"])
                                          for one in scheduler.pool_workers(store, row["generation"])})
                   for row in read_rows(store._connection, "pool_generations", columns=("generation", "activated_at"),
                                        order=("generation",))]
    workers = {worker for _, composition in generations for worker in composition} | {one[1] for one in switches}
    histories = {worker: [(at, 1, worker in composition, composition.get(worker), composition.get(worker))
                          for at, composition in generations] for worker in workers}
    for at, worker, old, new in switches:
        histories[worker].append((at, 0, True, tuple(old), tuple(new)))
    # Stable on (time, order): records of one instant keep their own sequence (generation order, receipt order).
    return ({worker: sorted(history, key=lambda one: one[:2]) for worker, history in histories.items()},
            set(generations[0][1]) if generations else set())


def _carriers_at(store, switches, moment, profiles):
    """The workers that carried one of PROFILES at MOMENT (copilot rounds 3-4, the legacy rule's ordering and
    membership), each from its records ordered by recorded time (`_profile_histories`); a worker counts only if both:
      1. it was a MEMBER of the pool then: its latest membership record at or before MOMENT (a worker added after it, or
         removed before it, is no candidate); with none (a Run submitted before any activation), the first activated
         generation's members;
      2. its latest profile evidence at or before MOMENT is a pinned profile; with none, what its first later evidence
         says it held until then (a switch's old profile, a generation's composition).
    Nothing recorded after MOMENT changes the answer."""
    histories, first = _profile_histories(store, switches)
    found = set()
    for worker, history in histories.items():
        known = [one for one in history if one[0] <= moment]
        if not (known[-1][2] if known else worker in first):
            continue
        evidence = [one for one in known if one[2]]
        later = [one for one in history if one[0] > moment and one[2]]
        if (evidence[-1][4] if evidence else later[0][3] if later else None) in profiles:
            found.add(worker)
    return found


def record_legacy(store, switches=(), remaps=None):
    """Record, once each, the logical eligibility (`eligibility`) of every stage an earlier build froze with eligible
    profiles and no worker ids, beside its verbatim record (a `stage.eligibility` act keyed by stage id). Called at
    every pool activation, which every start performs, with the image SWITCHES its instance's receipts record and
    REMAPS, the legacy remap its configuration carries (`_legacy`); a recorded stage is not read again."""
    from . import cost_tier
    for job_id, kind, key, identity, entries in _unrecorded(store):
        held = _legacy(store, job_id, kind, entries, switches, remaps)
        cost_tier.journal_once(store, identity, ELIGIBILITY_KIND, {"stage_id": key},
                               {"schema": SCHEMA, "stage_id": key, "job_id": job_id, "eligibility": held})


def _unrecorded(store):
    """`(job id, kind, stage id, record identity, eligible profiles)` of every stage an earlier build froze with
    eligible profiles and no worker ids whose logical eligibility is not recorded yet (`record_legacy`)."""
    from .documents import stage_id
    from ..records import read_rows
    for row in read_rows(store._connection, "submissions", columns=("document",), order=("submission_id",)):
        for job in json.loads(row["document"]).get("jobs", []):
            for frozen in job.get("stages", []):
                entries = own(frozen).get("eligible_profiles")
                if not entries or "worker_ids" in entries[0]:
                    continue
                key = stage_id(job["job_id"], frozen["kind"])
                identity = ELIGIBILITY_KIND + ":" + key
                if store.operation_record(identity) is None:
                    yield job["job_id"], frozen["kind"], key, identity, entries


def evidence_lost(store, switches, remaps, pruned):
    """0H6: `(job id, stage id)` of every stage whose legacy eligibility is not recorded yet (`_unrecorded`) and which
    the next activation (`record_legacy`, with the image SWITCHES) would record differently from the configuration's
    PRUNED remaps than from its REMAPS: the remap is the only evidence of that eligibility, and pruning destroys it."""
    return [(job_id, key) for job_id, kind, key, _identity, entries in _unrecorded(store)
            if _legacy(store, job_id, kind, entries, switches, remaps) != _legacy(store, job_id, kind, entries, switches, pruned)]
