"""Deterministic profile/template admission, durable replay and Docker caps."""
import copy
import json
import os
import unittest
from unittest.mock import patch

from baton_v12.contracts import ContractRefusal
from baton_v12.job_manager import execution_limits, submission, templates, episodes, episodes_of, worker_resources
from baton_v12.worker_manager import launch, oci, workspaces
from tests.job_manager import fixtures, test_templates
from tests.manager import scratch_fixture, test_oci  # 05R: execution starts deliver their scratch
from tests.tools import test_execution_limits


class ResourceCaps(fixtures.JobManagerCase):
    def setUp(self):
        super().setUp()
        self.vector = test_oci.Configured()
        self.vector.setUp()
        self.addCleanup(self.vector.doCleanups)
        self.counter = 0

    def resolve(self, requested=None, ceiling=None, template=None):
        config = test_templates.configuration()
        if ceiling is not None:
            for profile in config["profiles"].values():
                profile["resource_bounds"] = ceiling
        request = test_templates.request()
        if requested is not None:
            request["overrides"] = {"execution_limits": {"worker_resources": requested}}
        if template is not None:
            request["template"] = template
        return templates.resolve(request, configuration=config)

    def vector_for(self, store, phase, ceiling=None):
        stage = next(s for s in submission.stages_of(store, test_templates.JOB) if s["kind"] == phase)
        episode = episodes_of(store, stage["stage_id"])[-1]
        context = submission.job_execution_context(store, test_templates.JOB, attempt_id=episode["attempt_id"], runtime_input_digest=test_templates.INPUT, runtime_policy_digest=test_templates.POLICY)
        self.counter += 1
        home = os.path.join(self.root, str(self.counter))
        os.mkdir(home)
        delivery = launch.materialize(home, attempt_id=episode["attempt_id"], session="session", contract="contract", role="review" if phase == "design-review" else phase, job_execution=context)
        test_execution_limits.baton_worker.launched(delivery.document, place="fixture")
        os.makedirs(os.path.join(home, "responses", episode["attempt_id"]))
        storage = os.path.join(home, "storage")
        os.mkdir(storage)
        roots = workspaces.assignment_workspace(self.vector.group, storage, episode["attempt_id"])
        labels = dict(test_oci.LABELS, runtime_attempt_id=episode["attempt_id"])
        engine = test_oci.Engine([test_oci.answer(stdout=""), test_oci.answer(stdout="runtime-resource\n")])
        self.last_engine = engine
        adapter = scratch_fixture.Adapter("docker", engine, identity={"image_digest": test_oci.IMAGE, **{key: labels[key] for key in ("profile_digest", "policy_digest", "adapter_digest")}}, assignment_roots=roots, posture="execution", workspace_group=self.vector.group, launch_delivery=delivery, resource_bounds=ceiling)
        self.last_adapter = adapter
        adapter.start({"labels": labels, "operation_id": "resources"})
        argv = next(vector for vector in engine.vectors if vector[1] in ("run", "create"))
        self.assertNotIn("--memory-swap", argv)
        return (argv[argv.index("--cpus") + 1], int(argv[argv.index("--memory") + 1])), context

    def test_same_job_distinct_phase_caps_survive_restart_and_replay(self):
        asked = {"implementation": {"cpu_millis": 1500, "memory_bytes": 3 * 1024**3}, "review": {"cpu_millis": 500, "memory_bytes": 1024**3}}
        resolved = self.resolve(asked)
        document = templates.submission_for_admission(resolved)
        store = self.store()
        receipt = fixtures.admitted_submit(store, document)
        first, context = self.vector_for(store, "implementation")
        self.assertEqual(first, ("1.5", 3 * 1024**3))
        self.assertEqual(self.vector_for(store, "review")[0], ("0.5", 1024**3))
        self.assertEqual(context["execution_limits"]["requested"]["worker_resources"], asked)
        store.close()
        store = self.store("reopened")
        with patch.object(worker_resources, "DEFAULT", {"cpu_millis": 4000, "memory_bytes": 8 * 1024**3}):
            self.assertEqual(fixtures.admitted_submit(store, document), receipt)
            repeated, repeated_context = self.vector_for(store, "implementation")
            self.assertEqual(repeated, first)
            self.assertEqual(repeated_context, context)

    def test_default_future_and_historical_admissions(self):
        for generation in (0, 1, 2, 3):
            with self.subTest(generation=generation):
                # Separate real store per historical build; no row rewriting.
                self.job_path = os.path.join(self.root, f"generation-{generation}.sqlite3")
                store = self.store()
                document = test_templates.resolve(test_templates.request(), configuration=test_templates.configuration())["submission"]
                if generation < 3:
                    document["jobs"][0].pop("execution_limits", None)
                with patch.object(execution_limits, "CURRENT_GENERATION", generation):
                    receipt = fixtures.admitted_submit(store, document)
                store.close()
                store = self.store("restart")
                self.assertEqual(fixtures.admitted_submit(store, document), receipt)
                vector, context = self.vector_for(store, "implementation")
                self.assertEqual(vector, ("2", (4 if generation == 3 else 2) * 1024**3))
                self.assertEqual(context["execution_limits"]["compatibility_generation"], generation)
                stage_id = submission.stages_of(store, test_templates.JOB)[0]["stage_id"]
                prior = episodes_of(store, stage_id)[-1]
                episodes.end_episode(store, prior, "expired", 1)
                ended = episodes_of(store, stage_id)[-1]
                episodes.open_next(store, stage_id, ended)
                retried, retry_context = self.vector_for(store, "implementation")
                self.assertEqual(retried, vector)
                self.assertNotEqual(retry_context["attempt_id"], context["attempt_id"])
                self.assertEqual(retry_context["execution_limits"], context["execution_limits"])

    def test_design_review_uses_its_phase_not_shared_review_role(self):
        from baton_v12.job_manager import role_contract
        config = test_templates.configuration()
        config["profiles"]["design"] = dict(config["profiles"]["implementation"])
        request = test_templates.request(template=role_contract.DESIGN_TEMPLATE_2,
            overrides={"execution_limits": {"worker_resources": {
                "design-review": {"cpu_millis": 250, "memory_bytes": 1024**3},
                "review": {"cpu_millis": 1000, "memory_bytes": 2 * 1024**3}}}})
        held = templates.resolve(request, configuration=config)
        store = self.store()
        fixtures.admitted_submit(store, templates.submission_for_admission(held))
        self.assertEqual(self.vector_for(store, "design-review")[0], ("0.25", 1024**3))
        self.assertEqual(self.vector_for(store, "review")[0], ("1", 2 * 1024**3))

    def test_a_phase_is_any_stage_key_no_closed_list(self):
        # 084C3 (no phase is special): a team's stage key is a phase like any built-in's; only its spelling and the
        # count are checked here, and `templates.resolve` refuses a key outside the Job's template.
        held = worker_resources.requests({"qa": {"cpu_millis": 500}, "implementation": {}})
        self.assertEqual(held, {"qa": {"cpu_millis": 500}, "implementation": {}})
        for bad in ({"Not A Key": {}}, {"": {}}, {f"stage-{n}": {} for n in range(worker_resources.MAX_PHASES + 1)}):
            with self.subTest(keys=len(bad)), self.assertRaises(ContractRefusal):
                worker_resources.requests(bad)
        self.assertEqual(worker_resources.phase("qa"), "qa")

    def test_invalid_and_excessive_requests_refuse_before_admission(self):
        for key, value in (("cpu_millis", 0), ("cpu_millis", True), ("cpu_millis", 0.5), ("cpu_millis", "2"), ("cpu_millis", 2001), ("memory_bytes", -1), ("memory_bytes", 4 * 1024**3 + 1), ("memory_bytes", None), ("memory_bytes", 2**54)):
            with self.subTest(key=key, value=value), self.assertRaises(ContractRefusal):
                self.resolve({"implementation": {key: value}})
        for bad in ({"unknown": {}}, {"implementation": {"memory_swap": 123}}, {"integration": {"cpu_millis": 1}}):
            with self.subTest(bad=bad), self.assertRaises(ContractRefusal):
                self.resolve(bad)
        with self.assertRaises(ContractRefusal):
            self.resolve(ceiling={"cpu_millis": True, "memory_bytes": 1024**3})

    def test_profile_ceiling_and_partial_request(self):
        bound = {"cpu_millis": 6000, "memory_bytes": 8 * 1024**3}
        held = self.resolve({"implementation": {"cpu_millis": 4500, "memory_bytes": 6 * 1024**3}, "review": {"cpu_millis": 250}}, bound)
        store = self.store()
        fixtures.admitted_submit(store, templates.submission_for_admission(held))
        self.assertEqual(self.vector_for(store, "implementation")[0], ("4.5", 6 * 1024**3))
        self.assertEqual(self.vector_for(store, "review")[0], ("0.25", 4 * 1024**3))
        forged = copy.deepcopy(held["submission"])
        forged["jobs"][0]["execution_limits"]["worker_resources"]["implementation"]["cpu_millis"] = 6001
        self.job_path = os.path.join(self.root, "refusal.sqlite3")
        empty = self.store()
        with self.assertRaisesRegex(ContractRefusal, "worker cpu_millis exceeds profile ceiling 6000"):
            fixtures.admitted_submit(empty, forged)
        self.assertEqual(submission.job_rows(empty), [])

    def test_changed_pool_ceiling_refuses_launch_but_keeps_recovery_adapter(self):
        store = self.store()
        fixtures.admitted_submit(store, templates.submission_for_admission(self.resolve()))
        with self.assertRaisesRegex(ContractRefusal, "exceeds profile ceiling"):
            self.vector_for(store, "implementation", {"cpu_millis": 1000, "memory_bytes": 2 * 1024**3})
        self.assertEqual(self.last_engine.vectors, [])
        self.assertEqual(self.last_adapter.resource_caps, worker_resources.DEFAULT)
        # Recovery inspection is still available: the new launch refusal must
        # not strand an existing runtime behind a constructor failure.
        self.last_adapter.list({"labels": dict(test_oci.LABELS)})
        self.assertTrue(self.last_engine.vectors)

    def test_a_running_attempt_keeps_its_caps_across_a_worker_resize(self):
        # 099 (review r1): ONE attempt launched under the worker's old ceiling, then the worker's caps changed (`pool
        # set-resources`: its runtime profile is recomposed and the next start builds its adapter from the new
        # bounds) and the SAME attempt launched again, as a restart does: Docker gets the caps it was admitted with,
        # and its retry too. Lowered below them, the launch refuses rather than clamps (as before).
        store = self.store()
        fixtures.admitted_submit(store, templates.submission_for_admission(self.resolve()))
        before, context = self.vector_for(store, "implementation", dict(worker_resources.DEFAULT))
        self.assertEqual(before, ("2", 4 * 1024**3))
        raised = {"cpu_millis": 8000, "memory_bytes": 16 * 1024**3}
        vector, again = self.vector_for(store, "implementation", raised)
        self.assertEqual(again["attempt_id"], context["attempt_id"])
        self.assertEqual((vector, again), (before, context))
        self.assertEqual(self.last_adapter.resource_caps, worker_resources.DEFAULT)
        stage_id = next(s for s in submission.stages_of(store, test_templates.JOB) if s["kind"] == "implementation")["stage_id"]
        episodes.end_episode(store, episodes_of(store, stage_id)[-1], "expired", 1)
        episodes.open_next(store, stage_id, episodes_of(store, stage_id)[-1])
        retried, retry = self.vector_for(store, "implementation", raised)
        self.assertNotEqual(retry["attempt_id"], context["attempt_id"])
        self.assertEqual(retried, before)
        with self.assertRaisesRegex(ContractRefusal, "exceeds profile ceiling"):
            self.vector_for(store, "implementation", {"cpu_millis": 1000, "memory_bytes": 4 * 1024**3})
        self.assertEqual(worker_resources.admitted(context["execution_limits"], "implementation"), worker_resources.DEFAULT)
        self.assertEqual(worker_resources.text(worker_resources.admitted(context["execution_limits"], "implementation")),
                         "2 CPUs, 4 GiB")

    def test_template_roles_can_choose_different_caps_for_same_role(self):
        base = templates.template_document(templates.IMPLEMENTATION_REVIEW)
        registry = dict(templates.TEMPLATES)
        for name, cpu in (("small", 500), ("large", 1750)):
            definition = copy.deepcopy(base)
            definition["version"] = name
            definition["roles"][0]["resource_limits"] = {"cpu_millis": cpu}
            # A custom template names its own phases (SCH-1b, verify-001).
            for role, phase in zip(definition["roles"], ("Implementation", "Review")):
                role["phase"] = phase
            templates.check_template(definition)
            registry[name] = definition
        with patch.object(templates, "TEMPLATES", registry):
            small = self.resolve(template="small")
            large = self.resolve(template="large")
            self.assertEqual(small["execution_limits"]["requested"]["worker_resources"]["implementation"]["cpu_millis"], 500)
            self.assertEqual(large["execution_limits"]["requested"]["worker_resources"]["implementation"]["cpu_millis"], 1750)
            override = self.resolve({"implementation": {"cpu_millis": 1000}}, template="small")
            self.assertEqual(override["execution_limits"]["requested"]["worker_resources"]["implementation"]["cpu_millis"], 1000)


    # 0DM (owner 2026-12-26): caps chosen at schedule time, raisable on a held Job for its next attempt.
    def test_0DM_schedule_caps_launch_with_docker_memory(self):
        import argparse
        from tools import job_manager
        taken = argparse.Namespace(task="t", statement="s", source="installed", work_scope=["a"], test_scope=[],
                                   acceptance=["x"], template="implementation-review/1", job_id=None,
                                   submission_id=None, provider_turn_seconds=None, control_profile=None, instance=None,
                                   verification_command_seconds=None, cpus=["implementation=1.5"], memory=["10G"])
        asked = job_manager._creation_request(taken)["overrides"]["execution_limits"]["worker_resources"]
        self.assertEqual(asked, {"implementation": {"cpu_millis": 1500, "memory_bytes": 10 * 1024**3},
                                 "review": {"memory_bytes": 10 * 1024**3}})
        with self.assertRaisesRegex(ContractRefusal, "exceeds profile ceiling") as refused:
            self.resolve(asked)  # every eligible worker at 4 GiB
        self.assertEqual([one["label"] for one in refused.exception.exits], ["raise", "lower"])
        ceiling = {"cpu_millis": 4000, "memory_bytes": 16 * 1024**3}
        store = self.store()
        fixtures.admitted_submit(store, templates.submission_for_admission(self.resolve(asked, ceiling)))
        self.assertEqual(self.vector_for(store, "implementation", ceiling)[0], ("1.5", 10 * 1024**3))
        self.assertEqual(self.vector_for(store, "review", ceiling)[0], ("2", 10 * 1024**3))

    def test_0DM_phase_words_are_exact(self):
        kinds = ["implementation", "review"]
        self.assertEqual(worker_resources.phase_requests(["4"], ["review=512M"], kinds),
                         {"implementation": {"cpu_millis": 4000}, "review": {"cpu_millis": 4000, "memory_bytes": 512 * 1024**2}})
        self.assertEqual(worker_resources.phase_requests(None, None, kinds), {})
        for cpus, memory, said in ((None, ["reveiw=4G"], "this Job's phases are implementation, review"),
                                   (None, ["4G", "8G"], "names every phase twice"),
                                   (["review=1", "review=2"], None, "names phase review twice"),
                                   (["0.0005"], None, "--cpus is a CPU count"), (None, ["4X"], "--memory is a size"),
                                   (None, ["0", "implementation=1G", "review=1G"], "memory_bytes must be a positive")):
            with self.subTest(cpus=cpus, memory=memory), self.assertRaisesRegex(ContractRefusal, said):
                worker_resources.phase_requests(cpus, memory, kinds)

    def test_0DM_set_resources_reaches_the_next_attempt_only(self):
        from baton_v12.job_manager import resource_revisions
        store = self.store()
        fixtures.admitted_submit(store, templates.submission_for_admission(self.resolve()))
        large = {"cpu_millis": 4000, "memory_bytes": 16 * 1024**3}
        # A REVIEW attempt already launched (another phase) keeps its launch bytes whatever the implementation gets.
        reviewed, review = self.vector_for(store, "review", large)
        before, context = self.vector_for(store, "implementation", large)
        self.assertEqual(before, ("2", 4 * 1024**3))
        attempt = context["attempt_id"]
        memory = ["implementation=10G"]
        said = dict(job="0AB", selector="/i/instance.json", run=test_templates.JOB, cpus=None, memory=memory)
        actor = {"participant": "baton.slaw", "uid": 1000}

        def revise(runtimes, eligible, operation="raise-1", asked=memory):
            return resource_revisions.record(store, operation_id=operation, job_id=test_templates.JOB, actor=actor,
                                             held=worker_resources.asked(None, asked),
                                             runtimes=runtimes, eligible={"implementation": eligible}, said=dict(said, memory=asked))
        with self.assertRaisesRegex(ContractRefusal, "is running; caps change only between attempts") as running:
            revise({attempt: "running"}, [large])
        self.assertEqual([(one["label"], one["command"][1:]) for one in running.exception.exits], [
            ("status", ["job", "status", "0AB", "--instance", "/i/instance.json"]),
            ("retry", ["job", "set-resources", "0AB", "--memory", "implementation=10G", "--run", test_templates.JOB,
                       "--request-id", "raise-1", "--instance", "/i/instance.json"])])
        self.assertEqual(running.exception.exits[0]["command"][0], "baton-v12-stack")
        # Only the workers ELIGIBLE for the phase count: a larger worker the Run's bindings exclude is not passed.
        with self.assertRaisesRegex(ContractRefusal, "no configured implementation worker's own resource bounds hold") as above:
            revise({attempt: "quiescent"}, [worker_resources.DEFAULT])
        # The raise remedy names only the member asked above the default: it never lowers a worker's CPUs.
        self.assertEqual([(one["label"], one["command"][1:], one.get("fill")) for one in above.exception.exits], [
            ("raise", ["pool", "set-resources", "<worker-id>", "--memory", str(10 * 1024**3),
                       "--instance", "/i/instance.json"], ["<worker-id>"]),
            ("lower", ["job", "set-resources", "0AB", "--cpus", "implementation=<cpus>", "--memory",
                       "implementation=<size>", "--run", test_templates.JOB, "--request-id", "<new-request-id>",
                       "--instance", "/i/instance.json"], ["implementation=<cpus>", "implementation=<size>", "<new-request-id>"])])
        self.assertEqual(resource_revisions.revisions(store, test_templates.JOB), [])
        # A HELD FAILED attempt (stopped): recorded, attributed; every launched attempt keeps its own launch exactly.
        receipt = revise({attempt: "quiescent", review["attempt_id"]: "running"}, [worker_resources.DEFAULT, large])
        self.assertEqual((receipt["caps"], receipt["bounds"], sorted(receipt["before"]), receipt["actor"]),
                         ({"implementation": {"cpu_millis": 2000, "memory_bytes": 10 * 1024**3}}, {"implementation": large},
                          sorted([attempt, review["attempt_id"]]), actor))
        self.assertEqual(revise({attempt: "running"}, []), receipt)  # exact retry replays, whatever came since
        with self.assertRaises(ContractRefusal) as changed:
            revise({attempt: "quiescent"}, [large], asked=["implementation=12G"])
        self.assertEqual(changed.exception.code, "operation-collision")
        self.assertEqual(self.vector_for(store, "implementation", large), (before, context))
        self.assertEqual(self.vector_for(store, "review", large), (reviewed, review))
        admitted = submission.admitted_execution_limits_of(store, test_templates.JOB)
        self.assertEqual(worker_resources.admitted(admitted, "implementation"), worker_resources.DEFAULT)
        shown = submission.execution_limits_of(store, test_templates.JOB)
        self.assertEqual(worker_resources.text(worker_resources.admitted(shown, "implementation")), "2 CPUs, 10 GiB")
        # Its restart (`run start-phase` opens the phase's next episode) launches with the new caps; review keeps its own.
        stage_id = next(s for s in submission.stages_of(store, test_templates.JOB) if s["kind"] == "implementation")["stage_id"]
        episodes.end_episode(store, episodes_of(store, stage_id)[-1], "failed", 1)
        episodes.open_next(store, stage_id, episodes_of(store, stage_id)[-1])
        restarted, retry = self.vector_for(store, "implementation", large)
        self.assertNotEqual(retry["attempt_id"], attempt)
        self.assertEqual(restarted, ("2", 10 * 1024**3))
        # A WAITING attempt not yet reserved takes a later revision; a worker that cannot hold it refuses launch.
        episodes.end_episode(store, episodes_of(store, stage_id)[-1], "failed", 1)
        episodes.open_next(store, stage_id, episodes_of(store, stage_id)[-1])
        second = revise({attempt: "destroyed", retry["attempt_id"]: "destroyed"}, [large], "raise-2", ["implementation=12G"])
        self.assertLessEqual({attempt, retry["attempt_id"]}, set(second["before"]))
        self.assertEqual(self.vector_for(store, "implementation", large)[0], ("2", 12 * 1024**3))
        launched = submission.job_execution_context(store, test_templates.JOB, attempt_id=retry["attempt_id"],
                                                    runtime_input_digest=test_templates.INPUT, runtime_policy_digest=test_templates.POLICY)
        self.assertEqual(launched, retry)
        with self.assertRaisesRegex(ContractRefusal, "exceeds profile ceiling") as ceiling:
            self.vector_for(store, "implementation", worker_resources.DEFAULT)
        self.assertEqual([one["label"] for one in ceiling.exception.exits], ["raise", "lower"])

    def test_0DM_a_revision_starts_from_every_phase_current_caps(self):
        from baton_v12.job_manager import resource_revisions
        store = self.store()
        fixtures.admitted_submit(store, templates.submission_for_admission(self.resolve()))
        large = {"cpu_millis": 4000, "memory_bytes": 16 * 1024**3}
        said = dict(job="0AB", selector="/i/instance.json", run=test_templates.JOB, cpus=None, memory=None)

        def revise(operation, cpus=None, memory=None):
            return resource_revisions.record(store, operation_id=operation, job_id=test_templates.JOB, actor={},
                                             held=worker_resources.asked(cpus, memory), runtimes={},
                                             eligible={"implementation": [large], "review": [large]},
                                             said=dict(said, cpus=cpus, memory=memory))
        revise("r-1", memory=["implementation=12G"], cpus=["implementation=3"])
        # An every-phase value sets that member on EVERY phase over the earlier per-phase one; unnamed members stay.
        receipt = revise("r-2", memory=["6G"])
        self.assertEqual(receipt["caps"], {"implementation": {"cpu_millis": 3000, "memory_bytes": 6 * 1024**3},
                                           "review": {"cpu_millis": 2000, "memory_bytes": 6 * 1024**3}})
        # A phase's own value in the same command wins for that phase.
        receipt = revise("r-3", cpus=["1", "review=4"])
        self.assertEqual({kind: one["cpu_millis"] for kind, one in receipt["caps"].items()}, {"implementation": 1000, "review": 4000})
        shown = submission.execution_limits_of(store, test_templates.JOB)
        self.assertEqual([worker_resources.text(worker_resources.admitted(shown, kind)) for kind in ("implementation", "review")],
                         ["1 CPU, 6 GiB", "4 CPUs, 6 GiB"])
        # Only the Run's phases are accepted; the refusal names them.
        with self.assertRaisesRegex(ContractRefusal, "name reveiw: this Job's phases are implementation, review"):
            revise("r-4", memory=["reveiw=4G"])
        self.assertEqual(len(resource_revisions.revisions(store, test_templates.JOB)), 3)

    def test_0DM_a_job_with_no_run_is_refused_with_its_schedule(self):
        from tools import job_command
        place = "/i/instance.json"
        refusal = job_command.no_run_refusal("0AB", "its caps are chosen when it is scheduled", place,
                                             ways=[job_command._schedule_with_caps("0AB", place)])
        # Whatever was typed, the exit is the one `job schedule` line with the caps as placeholders the operator types.
        [schedule] = refusal.exits
        self.assertEqual((schedule["label"], schedule["command"][1:4], schedule["command"][-4:]),
                         ("schedule", ["job", "schedule", "0AB"], ["--cpus", "<cpus>", "--memory", "<memory>"]))
        self.assertLessEqual({"<cpus>", "<memory>"}, set(schedule["fill"]))
        self.assertIn("--instance", schedule["command"])

    def test_0DM_the_raise_exit_lifts_only_what_is_short(self):
        from baton_v12.job_manager import creation, job_words
        need = {"cpu_millis": 2000, "memory_bytes": 10 * 1024**3}
        [raised, _] = job_words.caps_exits(need, "/i/instance.json", lane=[{"cpu_millis": 1000, "memory_bytes": 16 * 1024**3}])
        self.assertEqual(raised["command"][1:], ["pool", "set-resources", "<worker-id>", "--cpus", "2", "--instance", "/i/instance.json"])
        [both, _] = job_words.caps_exits(need, "/i/instance.json", lane=[{"cpu_millis": 1000, "memory_bytes": 4 * 1024**3}])
        self.assertEqual(both["command"][4:8], ["--cpus", "2", "--memory", str(10 * 1024**3)])
        # Two real workers, each short in one member (0DQ: equally close): one raise per worker, each by its worker id
        # with ITS caps, never the lane's 4 CPUs / 16 GiB, which no worker has.
        lane = [dict(worker_id="w-a", cpu_millis=1000, memory_bytes=16 * 1024**3), dict(worker_id="w-b", cpu_millis=4000, memory_bytes=4 * 1024**3)]
        with self.assertRaises(ContractRefusal) as refused:
            creation.fit_one_worker({"implementation": lane}, {"implementation": need}, selector="/i/instance.json")
        [first, second, lower] = refused.exception.exits
        self.assertEqual([one["label"] for one in refused.exception.exits], ["raise", "raise", "lower"])
        self.assertEqual(first["command"][1:6], ["pool", "set-resources", "w-a", "--cpus", "2"])
        self.assertEqual(second["command"][1:6], ["pool", "set-resources", "w-b", "--memory", str(10 * 1024**3)])
        self.assertIn("raise worker w-a's short caps (now at 1 CPU, 16 GiB)", first["text"])
        self.assertIn("or raise worker w-b's short caps (now at 4 CPUs, 4 GiB)", second["text"])
        self.assertNotIn("4 CPUs, 16 GiB", first["text"] + second["text"])
        # A lane ceiling (a stage's `resource_bounds`) is no worker: the raise names only what is above it, no caps claimed.
        with self.assertRaises(ContractRefusal) as ceiling:
            worker_resources.resolve(need, {"cpu_millis": 4000, "memory_bytes": 4 * 1024**3})
        [raised, _] = ceiling.exception.exits
        self.assertEqual(raised["command"][4:6], ["--memory", str(10 * 1024**3)])
        self.assertNotIn("now at", raised["text"])


class InstalledProfiles(unittest.TestCase):
    def test_pool_composition_pins_bounds_and_changes_profile_digest(self):
        from tests.tools import test_pool
        fixture = test_pool.ComposingCase()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        default = fixture.composing()["worker"]["deployment"]
        bound = {"cpu_millis": 6000, "memory_bytes": 8 * 1024**3}
        custom_worker = fixture.composing(resource_bounds=bound)["worker"]
        custom = custom_worker["deployment"]
        self.assertEqual(default["resource_bounds"], worker_resources.DEFAULT)
        self.assertEqual(custom["resource_bounds"], bound)
        self.assertNotEqual(default["profile_digest"], custom["profile_digest"])
        from tools import pool
        with self.assertRaises(pool.PoolRefusal):
            fixture.composing(resource_bounds={"cpu_millis": True, "memory_bytes": 4 * 1024**3})
        from tools import single_worker
        from tools import pool
        configured = pool.admitted(fixture.held, custom_worker, "principal:resource-test")["deployment"]
        configured["nominated_source"] = fixture.checkout
        self.assertEqual(single_worker._held(configured)["resource_bounds"], bound)

    def test_serving_uses_each_jobs_admitted_caps(self):
        fixture = test_execution_limits.TheComposedObservationAdoptsTwoJobsConfiguredLaunches()
        fixture.A = {"worker_resources": {"implementation": {"cpu_millis": 750, "memory_bytes": 1024**3}}}
        fixture.B = {"worker_resources": {"implementation": {"cpu_millis": 1250, "memory_bytes": 3 * 1024**3}}}
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        held, stages, exchanges = fixture._served()
        for job, cpu, ram in (("job-a", "0.75", 1024**3), ("job-b", "1.25", 3 * 1024**3)):
            attempt = stages[job]["attempt_id"]
            vectors = [argv for argv in fixture.case.engine.starts if f"baton.v12.runtime_attempt_id={attempt}" in argv]
            self.assertEqual(len(vectors), 1)
            argv = vectors[0]
            self.assertEqual(argv[argv.index("--cpus") + 1], cpu)
            self.assertEqual(argv[argv.index("--memory") + 1], str(ram))


class ShownCaps(unittest.TestCase):
    """099: the caps every attempt of a Run's phase runs with, as `job status` (`resources`) and the TUI Details'
    phase head (`job_observation.phase_head`, also `job rounds`) show them -- the Job's admitted caps, never a
    worker's later ceiling."""

    def job(self, generation, requested):
        return {"job_id": "run-1", "stages": [{"stage_id": "run-1/implementation", "kind": "implementation"},
                                              {"stage_id": "run-1/review", "kind": "review"}],
                "execution_limits": execution_limits.resolved(requested, generation)}

    def test_the_admitted_caps_of_each_phase_are_shown_in_owner_words(self):
        from tools import job_observation, work_show
        job = self.job(3, {"worker_resources": {"implementation": {"cpu_millis": 8000, "memory_bytes": 16 * 1024**3},
                                                "review": {"cpu_millis": 1500, "memory_bytes": 512 * 1024**2}}})
        self.assertEqual(job_observation.phase_caps(job, "implementation"), "8 CPUs, 16 GiB")
        self.assertEqual(work_show._resources({"jobs": [job]}, ["run-1"]), [
            {"run": "run-1", "phase": "implementation", "stage_id": "run-1/implementation", "caps": "8 CPUs, 16 GiB"},
            {"run": "run-1", "phase": "review", "stage_id": "run-1/review", "caps": "1.5 CPUs, 512 MiB"}])
        self.assertEqual(job_observation.phase_head({"state": "running", "round": 1, "caps": "8 CPUs, 16 GiB"}),
                         "running · round 1 · caps 8 CPUs, 16 GiB")
        # A HISTORICAL ADMISSION shows its own generation's defaults; a Run publishing no limits shows none.
        self.assertEqual(job_observation.phase_caps(self.job(2, None), "implementation"), "2 CPUs, 2 GiB")
        self.assertIsNone(job_observation.phase_caps({"job_id": "run-1"}, "implementation"))
        # A HOST PHASE (appended after a manual takeover) runs on no worker, so it shows no caps.
        self.assertIsNone(job_observation.phase_caps(job, "host"))
        # 09H r1: a TEMPLATE STAGE KEYED `host` (a frozen kind) is a worker phase and shows its caps.
        keyed = dict(job, stages=job["stages"] + [{"stage_id": "run-1/host", "kind": "host", "stage_kind": "produce"}])
        self.assertEqual(job_observation.phase_caps(keyed, "host"), "2 CPUs, 4 GiB")
        self.assertEqual(job_observation.phase_head({"state": "running"}), "running")
        self.assertEqual(work_show._resources(ValueError("unread"), ["run-1"])[0]["state"], "UNKNOWN")
