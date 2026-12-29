"""Prepare and finish the worker configuration part of a stopped runtime upgrade."""
from baton_v12 import instance_paths
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from baton_v12 import provider_policy
from tools import instance, pool, worker_image_upgrade as images
from tools.runtime_upgrade import UpgradeRefusal, carried_reader, settle_refusal, unresolved
from tools.worker_image_upgrade import file_identity, identities, stored_identity


def selection(path, *, host=True):
    """The worker image selection at `path`, checked. `host=False` is its content part alone (DESIGN DEP-3a: `instance
    check-dump` on any host): the source is answered as written, not resolved on this host."""
    request = json.loads(Path(path).read_bytes())
    if not isinstance(request, dict) or set(request) != {"source", "workers"} or not isinstance(request["source"], str):
        raise UpgradeRefusal("worker-images requires a source directory and a list of workers")
    rows = request["workers"]
    if not isinstance(rows, list) or not rows:
        raise UpgradeRefusal("worker-images requires at least one provider worker")
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"worker", "from_image", "image", "cli_build"} or not all(isinstance(v, str) for v in row.values()):
            raise UpgradeRefusal("invalid worker image selection")
        if not all(re.fullmatch(r"sha256:[0-9a-f]{64}", row[k]) for k in ("from_image", "image")) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", row["cli_build"]):
            raise UpgradeRefusal("worker-images requires immutable image IDs and exact CLI versions")
    if len({row["worker"] for row in rows}) != len(rows):
        raise UpgradeRefusal("worker-images repeats a worker")
    return dict(source=str(Path(request["source"]).resolve()) if host else request["source"],
                workers=sorted(rows, key=lambda r: r["worker"]))


def prior_status(document, place):
    # The manifest-verified installed executable checks the old policy using its
    # own strict validator. A successful live durable read includes construction
    # of the complete observation configuration, even for an empty Job store.
    environment = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    if "LD_LIBRARY_PATH_ORIG" in environment:
        environment["LD_LIBRARY_PATH"] = environment["LD_LIBRARY_PATH_ORIG"]
    elif getattr(sys, "frozen", False):
        environment.pop("LD_LIBRARY_PATH", None)
    proc = subprocess.run([document["command"], "status", "--instance", str(place), "--json", "--archive", "all"],
                          capture_output=True, env=environment)
    if proc.returncode:
        raise UpgradeRefusal("installed runtime refused its deployment or stores; run its status --json --archive all for details")
    return json.loads(proc.stdout)


def paths(document):
    return (Path(document["destination"]) / "install-inputs.json", Path(document["deployment"]))


def prepared(document, batch):
    """The prepared install inputs and deployment of BATCH as the instance uses them: a batch records them as written
    (`instance_paths.at`, Rule B), so no instance location enters the upgrade intent, its digest or the journal."""
    return [instance_paths.loaded(one, document["destination"]) for one in batch["after"]]


# Run only the image's adapter constructor. No provider, credentials, mounts or network.
PROBE = """import json, sys
sys.path.insert(0, %r)
import provider_policy
selection, options = json.loads(sys.argv[1])
print(provider_policy.digest(provider_policy.adapter(selection, **options)))
"""
IMAGE_PROBE = PROBE % "/opt/baton"


def realized(root, operand):
    """What the `provider_policy` package under `root` (04X: a release's worker-context, `python/src/baton_v12`,
    holds the one its images install) realizes for the probe OPERAND (`probe_operand`): PROBE's answer, computed in
    THIS process. 0HF (review r1 #4): a frozen runtime has no interpreter to run PROBE with (its executable is the
    bundle), so the target's package is loaded from its files under a name of its own -- never this build's
    `baton_v12.provider_policy` -- and asked directly. It imports only itself and the standard library. As PROBE's
    `-B`, nothing is written: a `__pycache__` in a worker-context would fail its own verification."""
    import hashlib
    import importlib.util
    package = Path(root) / "provider_policy"
    name = "_baton_target_policy_" + hashlib.sha256(str(package).encode()).hexdigest()[:16]
    selection, options = json.loads(operand)
    # Held for the call too: the package imports some of its own modules lazily, inside its functions.
    writes, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        module = sys.modules.get(name)
        if module is None:
            spec = importlib.util.spec_from_file_location(name, package / "__init__.py",
                                                          submodule_search_locations=[str(package)])
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                del sys.modules[name]
                raise
        return module.digest(module.adapter(selection, **options))
    finally:
        sys.dont_write_bytecode = writes


provider_workers = images.installed_worker.provider_workers


def probe_operand(worker):
    """The probe's one operand: the worker's stored selection and adapter options."""
    dep = worker["deployment"]
    # 084B1c: the adapter's own variant, never the worker's role (a worker may name none).
    options = dict(network=dep["network"], **provider_policy.adapter_options(dep["provider_contract"]["adapter"]))
    return json.dumps([dep["provider_contract"]["selection"], options])


def changed_adapters(deployment, realize):
    """04X: the provider workers whose stored adapter digest is not what `realize(operand)`,
    a build's probe answer, says that build realizes for the same selection."""
    return [w["worker_id"] for w in provider_workers(deployment)
            if realize(probe_operand(w)) != w["deployment"]["adapter_digest"]]


def kept(deployment, source):
    """0AS round 3: the complete selection keeping every provider worker at its own image and CLI build -- a team
    image's selection (`release._worker_plan`), and the plan an upgrade without --worker-images applies when a held
    worker's adapter must follow changed instructions (`runtime_upgrade.upgrade`)."""
    return dict(source=str(source), workers=[dict(
        worker=w["worker_id"], from_image=w["deployment"]["image_digest"], image=w["deployment"]["image_digest"],
        cli_build=w["deployment"]["provider_contract"]["selection"]["cli_build"]) for w in provider_workers(deployment)])


def plan(deployment, record, source):
    """04X: the complete `--worker-images` selection moving every provider worker from its
    current pin to the image `record` (a worker-images record) holds, at the same CLI build."""
    rows = []
    for worker in provider_workers(deployment):
        dep = worker["deployment"]
        selected = dep["provider_contract"]["selection"]
        built = record["providers"].get(selected["provider"]) or {}
        if not built.get("digest"):
            raise UpgradeRefusal("the worker-images record has no built " + selected["provider"] + " image for "
                                 + worker["worker_id"])
        if built["cli_build"] != selected["cli_build"]:
            raise UpgradeRefusal("the built " + selected["provider"] + " image has CLI " + built["cli_build"] + " and "
                                 + worker["worker_id"] + " is configured for CLI " + selected["cli_build"])
        rows.append(dict(worker=worker["worker_id"], from_image=dep["image_digest"], image=built["digest"],
                         cli_build=selected["cli_build"]))
    return dict(source=str(source), workers=rows)


def qualify_plan(deployment, selected, adapters, held=()):
    """04X: every planned row qualified before any stop, exactly as `prepare` qualifies it after. 0AS: but a worker
    `held` on its stale team image, which keeps its image and is not qualified against the new worker code.

    The worker as the plan will configure it -- `replacement`'s identity for
    the planned image and CLI build (image, content-named profile, input
    manifest), as `prepare` composes it after the stop, with the adapter digest
    the target build realizes for its stored selection (`adapters`) -- through
    `qualify`: `docker image inspect` and the installed
    tree against the source, the CLI build, the in-image adapter probe; then
    its delivered verifier layouts, as `stale_layout` judges them.
    """
    from copy import deepcopy
    for row in selected["workers"]:
        if row["worker"] in held:
            continue
        worker = deepcopy(images.worker_in(deployment, row["worker"]))
        dep = worker["deployment"]
        dep.update(images.replacement(worker, row["image"], row["cli_build"]), adapter_digest=adapters[row["worker"]])
        qualify(worker, selected["source"], row["cli_build"])
        images.stale_layout(dep, row["from_image"])


def qualify(worker, source, build):
    evidence = images.qualify(worker, source, build)
    dep = worker["deployment"]
    operand = probe_operand(worker)
    answer = images.installed_worker._docker("docker", "run", "--rm", "--init", "--pull=never", "--network=none", "--read-only",
        "--cap-drop=ALL", "--security-opt=no-new-privileges", "--entrypoint", "python3", dep["image_digest"],
        "-I", "-B", "-c", IMAGE_PROBE, operand)
    if answer.strip() != dep["adapter_digest"].encode("ascii"):
        raise UpgradeRefusal("image does not realize the selected adapter for " + worker["worker_id"])
    return dict(evidence, adapter_digest=dep["adapter_digest"])


def prepare(document, place, wanted, *, prior_reader=None, held=(), again=None):
    """0AS: a worker `held` on its stale team image (`runtime_upgrade._current_images`) keeps it: it is re-composed
    on that same image (review r1 item 2: its stored adapter is this build's realization, so the new runtime reads
    the configuration) but not qualified -- the image's own adapter is stale until it is rebuilt, and the worker is
    NOT READY until then -- and `publish` retires nothing of it."""
    if any(p.is_symlink() for p in paths(document)):
        raise UpgradeRefusal("worker configuration must be local regular files")
    inputs, deployment = [pool.read_configuration(p) for p in paths(document)]
    if deployment["authority_uuid"] != document["authority_uuid"] or pool.job_store_of(deployment) != document["job_store"]:
        raise UpgradeRefusal("deployment and selector identify different stores")
    workers = {w["worker_id"] for w in deployment["workers"] if w["deployment"].get("provider_contract")}
    if workers != {r["worker"] for r in wanted["workers"]} or workers != {
            w["worker_id"] for w in inputs["workers"] if w["deployment"].get("provider_contract")}:
        raise UpgradeRefusal("select every configured provider worker exactly once")
    status = (prior_reader or prior_status)(document, place)
    check_settled(status, wanted, document, again)
    after = images.prepare_workers(deployment, inputs, wanted["workers"])
    evidence = {}
    for row in (row for row in wanted["workers"] if row["worker"] not in held):
        worker = images.worker_in(after[1], row["worker"])
        evidence[row["worker"]] = qualify(worker, wanted["source"], row["cli_build"])
        images.stale_layout(worker["deployment"], row["from_image"])
    return dict(request=wanted, before=[stored_identity(p, d) for p, d in zip(paths(document), (inputs, deployment))],
                after=[instance_paths.at(p, d) for p, d in zip(paths(document), after, strict=True)], qualification=evidence, **({"held": sorted(held)} if held else {}),
                previous_adapters={w["worker_id"]: w["deployment"]["adapter_digest"] for w in deployment["workers"] if w["worker_id"] in workers})


def check_settled(status, wanted, document, again=None):
    """0BN: a worker still running refuses naming the working order (`settle_refusal`; `again`, the refused upgrade
    as (argv, text) pairs) as exits. 0E5 DEPLOY RULE (review r5): classified by the one records-only function
    (`carried_reader`); an attempt that holds only records is carried, never refused -- recorded and said by the
    upgrade once it has succeeded (`runtime_upgrade.carry`, review r6)."""
    from baton_v12 import exits
    moved = carried_reader(document)
    for row in wanted["workers"]:
        if unresolved(status, worker_id=row["worker"], carried=moved):
            prose, order = settle_refusal(status, instance.layout(document["destination"]), worker_id=row["worker"],
                                          identity=document.get("identity"), again=again, carried=moved,
                                          why="A worker's image or adapter is replaced only when nothing on it is, or "
                                              "may be, executing. Nothing was changed.")
            raise exits.attach(UpgradeRefusal("worker upgrade " + prose), order)


def validate(document, batch, reader, again=None):
    # Read original stores through the new runtime with the complete target
    # deployment, without publishing any part of it. Repeat after interruption.
    for p, old, new in zip(paths(document), batch["before"], batch["after"], strict=True):
        # A batch an earlier build recorded holds its documents and identities as that build wrote them (`identities`).
        if p.is_symlink() or not {old, stored_identity(p, new)} & set(identities(p, pool.read_configuration(p))):
            raise UpgradeRefusal(f"{p.name} differs from both recorded configurations")
    with tempfile.NamedTemporaryFile(dir=document["destination"], mode="w", suffix=".json") as draft:
        json.dump(batch["after"][1], draft)
        draft.flush()
        status = reader(instance.settings(dict(document, deployment=draft.name)))
    check_settled(status, batch["request"], document, again)
    return status   # 0E5 (review r6): the settled read, which the upgrade's success step carries from


def publish(document, batch):
    for path, new in zip(paths(document), batch["after"], strict=True):
        if instance_paths.at(path, pool.read_configuration(path)) != instance_paths.at(path, new):
            instance.publish(path, instance_paths.at(path, new))
    for row in batch["request"]["workers"]:
        if row["worker"] in batch.get("held", ()):
            continue
        worker = images.worker_in(prepared(document, batch)[1], row["worker"])
        images.retire_stale_layout(worker["deployment"], row["from_image"])


def receipt(batch):
    return dict(request=batch["request"], before=batch["before"], after=[file_identity(d) for d in batch["after"]],
                previous_adapters=batch["previous_adapters"],
                adapters={row["worker"]: images.worker_in(batch["after"][1], row["worker"])["deployment"]["adapter_digest"]
                          for row in batch["request"]["workers"]}, qualification=batch["qualification"])


def verify_completed(document, wanted, runtime_digest):
    from tools.runtime_upgrade import HISTORY
    journal = Path(document["destination"]) / HISTORY
    if journal.exists():
        for line in reversed(journal.read_text().splitlines()):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            workers = row.get("workers", {})
            if row["to"]["runtime"]["digest"] == runtime_digest and workers.get("request") == wanted:
                if len(workers["after"]) == len(paths(document)) and all(
                        one in identities(p, pool.read_configuration(p)) for one, p in zip(workers["after"], paths(document))):
                    return
                break
    raise UpgradeRefusal("no completed runtime upgrade matches these worker images and installed configuration")
