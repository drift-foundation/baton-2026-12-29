"""Retained timeout proposal cancellation over disposable stores and synthetic runtime I/O."""
from contextlib import contextmanager
import contextlib
import copy
import json
import os
import subprocess
import sys
import shlex
import unittest
from pathlib import Path
from unittest import mock

from baton_v12.job_manager import sweep
from baton_v12.worker_manager import model_attribution
from tests.job_manager import fixtures
from tests.tools import test_provider_selection as providers

# 0DF r2: the CAPTURED real Claude transcript (TESTING.md: provider output is proved against captured output).
TRANSCRIPTS = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts"
CLAUDE_REAL = "11111111-2222-4333-8444-555555555555"


def _stream_replay():
    """0DF: A SIMULATED `--output-format stream-json` replay. No captured stream-json exists in the tree (only the
    captured, sanitized session TRANSCRIPT above; a live capture needs the owner), so the ENVELOPE is the CLI's
    documented event shape -- a `system`/`init` event naming the session, then one `user`/`assistant` event per
    conversation message -- while every MESSAGE is the captured transcript's own (`message` of its `user` and
    `assistant` records), cut to those events. The terminal `result` line is the harness's (`fake.terminal`)."""
    events = [{"type": "system", "subtype": "init", "session_id": CLAUDE_REAL, "cwd": "/output"}]
    for line in (TRANSCRIPTS / (CLAUDE_REAL + ".jsonl")).read_bytes().splitlines():
        record = json.loads(line)
        if record.get("type") in ("user", "assistant") and type(record.get("message")) is dict:
            events.append({"type": record["type"], "message": record["message"], "parent_tool_use_id": None,
                           "session_id": CLAUDE_REAL, "uuid": record.get("uuid")})
    return b"".join(json.dumps(one).encode() + b"\n" for one in events)


STREAM = _stream_replay()
# 0E5: the fixture's label for a status read as an installed runtime from before this change publishes it
# (drain-status safety blockers only, no `attempts`); a description, never a release number (07J).
INSTALLED_LEGACY = "installed-legacy"


class RetainedProposalCancellation(unittest.TestCase):
    def test_field_timeout_cancellation_and_restart(self):
        case = providers.CodexToClaude()
        self.addCleanup(case.doCleanups)
        case.setUp()
        scenario(case)

    def test_shallow_timeout_proposal_cancellation_and_restart(self):
        case = providers.CodexToClaude()
        self.addCleanup(case.doCleanups)
        vcs = case.vcs
        def with_parent(*args):
            answer = vcs(*args)
            if args[0] == 'commit':
                vcs('commit', '--allow-empty', '--quiet', '-m', 'Declared base above historical root')
            return answer
        with mock.patch.object(case, 'vcs', side_effect=with_parent):
            case.setUp()
        scenario(case, shallow=True)

    def test_safety_refusals_preserve_ownership_until_remedy(self):
        case = providers.CodexToClaude()
        self.addCleanup(case.doCleanups)
        case.setUp()
        scenario(case, safety=True)



class HeldUnableWriterOwnership(unittest.TestCase):
    """Work 03U round 3: a writer is left to the held-unable cancellation ONLY
    when that owner's precondition holds (`cancellation.held_unable_selected`)."""

    def test_a_fence_selected_held_unable_writer_is_left_to_retire_held_unable(self):
        # (a) The shared scenario runs the serving tick (with 03U's retirement)
        # after cancellation and asserts the writer stays `active` until
        # `retire_held_unable` -> `retire_settled_unable_writer` revokes it.
        case = providers.CodexToClaude()
        self.addCleanup(case.doCleanups)
        case.setUp()
        scenario(case, owner_settled=True)

    def test_an_unable_writer_the_fence_did_not_select_is_retired_by_the_tick(self):
        """(b) The same ceased, owner-settled unable attempt, but the fence does
        not select it (SIMULATED: `cancellation.selected_attempt` answers False,
        the shape of 023's superseded attempt 2). No existing owner will retire
        it, so the tick does, and the barrier's custody hold clears."""
        from baton_v12.job_manager import admission_drain, cancellation
        from baton_v12.worker_manager import review_cycles

        class Done(Exception):
            pass
        seen = {}

        def unselected(case, job, control, composed):
            attempts = [row[0] for row in control._connection.execute("SELECT runtime_attempt_id FROM line_writers WHERE state='active'")]
            self.assertEqual(len(attempts), 1)
            with mock.patch.object(cancellation, 'selected_attempt', return_value=False):
                report = admission_drain.retire_ceased_writers(job, composed, control)
            seen['report'] = report
            writer = control._connection.execute("SELECT state, revocation_reason FROM line_writers WHERE runtime_attempt_id=?", (attempts[0],)).fetchone()
            seen['writer'] = (writer['state'], writer['revocation_reason'])
            seen['active'] = control._connection.execute("SELECT COUNT(*) FROM line_writers WHERE state='active'").fetchone()[0]
            raise Done()

        case = providers.CodexToClaude()
        self.addCleanup(case.doCleanups)
        case.setUp()
        with self.assertRaises(Done):
            scenario(case, owner_settled=True, after_settlement=unselected)
        self.assertEqual(seen['report']['refused'], [])
        self.assertEqual(len(seen['report']['retired']), 1)
        self.assertEqual(seen['writer'], ('revoked', 'released'))
        self.assertEqual(seen['active'], 0)


class ProviderTimeoutConclusion(unittest.TestCase):
    """Work 03V, the live shape of Run 252c022a: the provider turn is CUT at its
    7200 s bound (deterministic fake provider), the ending holds on attribution,
    and the runtime is then reclaimed. Real owners otherwise."""

    def timed_out(self):
        case = providers.CodexToClaude()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case, scenario(case, after_destroyed=lambda case, job, control, composed, attempt: (job, control, composed, attempt))

    def test_a_timed_out_turn_is_a_provider_failure_offering_its_retry(self):
        from baton_v12.job_manager import status
        from baton_v12.worker_manager import attempts, model_attribution, review_cycles
        from tools import job_observation
        case, (job, control, composed, attempt) = self.timed_out()
        failure = model_attribution.provider_failure(control, attempt)
        self.assertEqual({key: failure[key] for key in ("kind", "detail")}, {"kind": "timeout", "detail": "provider timed out at 7200s"})
        writer = case.worker_of(composed, "implementation").stage._prepared[attempt]["writer_id"]
        for _ in range(3):
            report = sweep(job, composed, now=fixtures.NOW)
            # The resumed-ending refusals of the live loop are gone.
            self.assertNotIn("still holds writer", str(report))
            self.assertNotIn("no committed ordinary cleanup", str(report))
        # Nothing pre-empted the owner: the writer still holds the line at its
        # checkpoint and the workspace is kept for the retry's custody.
        self.assertEqual(review_cycles.writer_of(control, writer)["state"], "active")
        self.assertEqual(attempts.attempt_runtime_of(control, attempt)["cleanup"], "pending")
        document = status(job, composed, observed_at=fixtures.NOW)
        view = document["jobs"][0]
        actions = job_observation.decision_actions(view, job_observation.job_view(document, view)["phases"])
        # 0BB: the held provider failure's Start, the installed command's argv (`job_observation.held_for_owner`).
        retry = [one for one in actions if one["command"].split()[1:3] == ["run", "start-phase"]]
        self.assertEqual(len(retry), 1, actions)
        self.assertIn("timeout", retry[0]["reason"])
        # And no attribution acceptance is offered for a provider failure.
        self.assertEqual(model_attribution.hold_refusal(control, attempt),
                         "provider failure: timeout is not acceptable work; retry the phase")

    def test_a_held_ending_with_a_committed_cleanup_still_takes_the_resume_proofs(self):
        """Negative: the repeated hold is answered only while the ending never
        got past it; a committed cleanup sends the call to the resume."""
        from baton_v12.job_manager import review_driver
        case, (job, control, composed, attempt) = self.timed_out()
        from baton_v12.contracts import ContractRefusal
        from baton_v12.worker_manager import intake, tokens
        worker = case.worker_of(composed, "implementation")
        held = worker.stage._prepared[attempt]
        policy = case.config["retention_policy_digest"]
        self.assertIsNotNone(policy)
        self.assertIsNotNone(review_driver._held_before_ending(control, attempt, writer_id=held["writer_id"], retention_policy_digest=policy))
        # The real cleanup owner refuses a committed cleanup while this
        # assignment is live ("still authorized to execute"), so that state is
        # only reachable after the ending; its reader is simulated here.
        with self.assertRaisesRegex(ContractRefusal, "still the live assignment"):
            intake.authorize_cleanup(control, worker.port, worker._adapter(held["boundary"]["roots"], None, None, None, stage={"job_id": "job-a", "stage_id": "job-a/implementation", "kind": "implementation"}, attempt_id=attempt),
                                     attempt_id=attempt, retention_policy_digest=policy, govern=tokens.workspace_governance())
        with mock.patch.object(review_driver, "cleanup_of", return_value={"cleanup": "retained"}):
            self.assertIsNone(review_driver._held_before_ending(control, attempt, writer_id=held["writer_id"], retention_policy_digest=policy))


def scenario(self, *, safety=False, shallow=False, owner_settled=False, interrupted_settlement=False, after_settlement=None, after_destroyed=None):
    from baton_v12.job_manager import cancellation, ending, scheduler, status, JobStore
    from baton_v12.worker_manager import frozen_output_of, intake, review_cycles, attempts, tokens, ControlStore
    from tools import stage_execution

    # Pin the field provider deadline in the admitted Job, then assert the
    # actual invocation receives it; a TimeoutExpired label alone is not proof.
    self.submission["schema"] = "baton.v12.job-submission/2"
    self.submission["jobs"][0]["execution_limits"] = {"provider_turn_seconds": 7200}
    # A second Job is deliberately dependency-blocked throughout this scenario.
    from baton_v12.job_manager import submission
    self.submission["jobs"].append(fixtures.job("job-b", stages=[fixtures.stage(work_id=fixtures.WORK_C,
        depends_on=[{"job_id": "job-a", "kind": "integration"}])]))
    held = providers.SelectedCase.reviewed(self, "changes-requested")
    job, control, composed = held.job, held.control, held.composed
    self.drive(job, composed, "implementation", "waiting", ticks=12)
    attempt, = [a for a in self.worker_of(composed, "implementation").stage._prepared if a != held.attempt_id]
    prior = model_attribution._read(control, "provider.attribution-ending", held.review)
    verdict = review_cycles.verdict_of(control, prior["verdict_id"])
    self.assertEqual(verdict["disposition"], "changes-requested")
    if shallow:
        line = review_cycles.line_of(control, verdict["line_id"])
        Path(line["line_path"], ".git", "shallow").write_text(self.base + "\n")
    uncertain = True
    base_engine = type(self.engine).__call__
    def inspect_engine(engine, argv, **kwargs):
        if argv[1] == "ps" and (argv[-1].startswith("name=") or argv[-1] == "{{.ID}}"):
            return engine.answer(status=1, stderr="fixture inventory unavailable") if uncertain and argv[-1] == "{{.ID}}" else engine.answer(stdout="")
        return base_engine(engine, argv, **kwargs)
    self.enterContext(mock.patch.object(type(self.engine), "__call__", inspect_engine))
    original = self.provider

    def failing_provider(**kwargs):
        run = original(**kwargs)
        def invoke(argv, **opts):
            if argv[:2] == ["codex", "exec"]:
                self.assertEqual(opts["timeout"], 7200)
                self.invocations.append(list(argv))
                self.write(os.path.join(opts["cwd"], "harness.py"), "print('partial timeout edit')\n")
                os.write(opts["stderr"], b"timeout (synthetic)\n")
                raise subprocess.TimeoutExpired(argv, 7200)
            return run(argv, **opts)
        return invoke

    with mock.patch.object(self, "provider", failing_provider):
        self.turn(control, "implementation", attempt, self.mounted(composed, "implementation", attempt))
    sweep(job, composed, now=fixtures.NOW)
    selected = model_attribution.selection_of(control, attempt)
    diagnostic = Path(selected["logs_root"], attempt, "provider.stderr.log")
    failure = diagnostic.read_bytes()
    self.assertIn(b"timeout (synthetic)", failure)
    self.assertEqual(Path(selected["logs_root"], attempt, "provider.stdout.log").read_bytes(), b"")
    account = model_attribution.assessment_of(control, attempt)
    self.assertEqual(account["cause"], "model-attribution-invalid")
    frozen = frozen_output_of(control, attempt)
    self.assertEqual(frozen["disposition"], "unable")
    receipt = intake.intake_receipt_of(control, attempt)
    job_id = self.submission["jobs"][0]["job_id"]
    def cancel_status():
        return cancellation.report(job, job_id, now=fixtures.NOW,
            observed_of=lambda entry: cancellation.observed_from(control, entry["attempt"]["attempt_id"]))

    other_before = (submission.job_of(job, "job-b"), submission.stages_of(job, "job-b"))
    from baton_v12.worker_manager import manifests
    manifest = manifests.load_manifest(control, frozen["manifest_digest"], "resultManifest")
    proposal = next(o for o in manifest["outputs"] if o["type"] == "git-change-proposal")
    # 06R (FILE-6): the timed-out turn's files are Baton's commit, which is not
    # the reviewed checkpoint's head.
    from baton_v12.job_manager.failure_analysis import baton_line_repository
    baton_head = self.vcs("-C", baton_line_repository(control, attempt)[1], "rev-parse", "HEAD").strip()
    self.assertNotEqual(baton_head, review_cycles.checkpoint_of(control, verdict["checkpoint_id"])["head_object"])
    artifact_bytes = {a["custody_locator"]: {str(p.relative_to(a["custody_locator"][7:])): p.read_bytes()
        for p in Path(a["custody_locator"][7:]).rglob("*") if p.is_file()} for a in receipt["artifacts"]}
    result = json.loads((Path(proposal["artifact"]["locator"][7:]) / "result.json").read_bytes())
    self.assertIn("timeout", str(result))
    self.assertIn("provider-failed", str(result))
    self.assertEqual(account["outcome"], "held")
    runtime = attempts.attempt_runtime_of(control, attempt)["runtime_id"]
    # Simulate external removal at the engine boundary. The real runtime owner observes it.
    self.engine.__dict__.setdefault("gone", set()).add(runtime)
    self.worker_of(composed, "implementation").refresh_runtime(dict(self.stage_for(attempt), attempt_id=attempt))
    self.assertEqual(attempts.attempt_runtime_of(control, attempt)["execution_runtime"], "destroyed")
    self.assertEqual(attempts.attempt_runtime_of(control, attempt)["cleanup"], "pending")
    if after_destroyed is not None:
        # Work 03V: the live shape stops here (timeout, held, runtime reclaimed);
        # the caller drives the ordinary conclusion instead of a cancellation.
        return after_destroyed(self, job, control, composed, attempt)
    starts, turns = list(self.engine.starts), list(self.invocations)
    cancellation.request(job, job_id=job_id, reason="retire failed correction")
    alloc = scheduler.allocation_of(job, attempt)
    row = attempts._require_attempt(control, attempt)
    domain = tokens.domain_of("workspace", tokens.workspace_identity(row))
    gen = tokens.generation_of(control, domain, execution=attempt, operation=attempts._start_operation_id(row))
    writer = self.worker_of(composed, "implementation").stage._prepared[attempt]["writer_id"]
    def restart():
        nonlocal job, control, composed
        composed.close()
        job.close()
        control.close()
        job = JobStore.open(self.job_path, authority_uuid=self.config["authority_uuid"], incarnation="retire-restart", clock=lambda: fixtures.NOW)
        control = ControlStore.open(self.control_path, incarnation="retire-restart", clock=lambda: fixtures.NOW)
        self.addCleanup(job.close)
        self.addCleanup(control.close)
        self.image_test_control = control
        composed = stage_execution.operations_from(self.composed_document(line_declared_base=self.base), job, control,
            engine_run=self.engine, credential_provider=lambda *args: self.fail("unexpected new credential request"),
            clock=lambda: fixtures.NOW, checkout=self.checkout)
        self.addCleanup(composed.close)
    if owner_settled:
        # D-l: the owner has already settled absence/custody and returned the
        # token before cancellation is resumed. The failed writer is still
        # active and its retained head must never become a publication.
        from baton_v12.job_manager import owner_settlement
        uncertain = False
        operands = dict(job_id=job_id, phase="implementation", attempt_id=attempt, operation_id="field-settlement")
        def settle_owner():
            return owner_settlement.settle(job, control, composed, operands,
                {"participant": "fixture-owner", "authority_uuid": self.config["authority_uuid"]}, {"fixture": "D-l"})
        if interrupted_settlement:
            from baton_v12.contracts import ContractRefusal
            with mock.patch.object(composed, "release_settled_assignment", side_effect=ContractRefusal("unavailable", "transport", "settlement interrupted after retained custody")):
                with self.assertRaisesRegex(ContractRefusal, "settlement interrupted"):
                    settle_owner()
            self.assertEqual(scheduler.allocation_of(job, attempt)["allocation_state"], "reserved")
        else:
            settled_owner = settle_owner()
            self.assertEqual(settled_owner["allocation"]["allocation_state"], "released")
        self.assertEqual(attempts.attempt_runtime_of(control, attempt)["cleanup"], "retained")
        self.assertEqual(review_cycles.writer_of(control, writer)["state"], "active")
        if after_settlement is not None:
            after_settlement(self, job, control, composed)
        restart()
        from baton_v12.worker_manager import answered_recovery
        original_token = answered_recovery.unable_workspace_token
        for changes in ({"returned": False}, {"container": "foreign-runtime"}, {"activating": True}):
            with mock.patch.object(answered_recovery, "unable_workspace_token", side_effect=lambda control, identity: dict(original_token(control, identity), **changes)):
                report = sweep(job, composed, now=fixtures.NOW)
            self.assertIn("settled unable retirement requires exact returned custody", str(report["spoken"]))
            self.assertEqual(review_cycles.writer_of(control, writer)["state"], "active")
            self.assertIsNone(ending.settlement_of(job, alloc["stage_id"], alloc["episode"]))
        # A lost reply after the writer retirement commits must replay without
        # recancelling an already-ended Authority assignment.
        retire = review_cycles.retire_settled_unable_writer
        from baton_v12.contracts import ContractRefusal
        def lost_reply(*args, **kwargs):
            retire(*args, **kwargs)
            raise ContractRefusal("unavailable", "transport", "lost settled retirement reply")
        with mock.patch.object(review_cycles, "retire_settled_unable_writer", side_effect=lost_reply):
            report = sweep(job, composed, now=fixtures.NOW)
        self.assertIn("lost settled retirement reply", str(report["spoken"]))
        self.assertEqual(review_cycles.writer_of(control, writer)["state"], "revoked")
        restart()
        for _ in range(3):
            report = sweep(job, composed, now=fixtures.NOW)
        self.assertIsNotNone(ending.settlement_of(job, alloc["stage_id"], alloc["episode"]), report)
        self.assertEqual(cancel_status()["shutdown"], "complete")
        self.assertEqual(review_cycles.writer_of(control, writer)["state"], "revoked")
        self.assertEqual(scheduler.allocation_of(job, attempt)["allocation_state"], "released")
        line = review_cycles.line_of(control, verdict["line_id"])
        self.assertEqual(line["current_checkpoint_id"], verdict["checkpoint_id"])
        self.assertEqual(self.worker_of(composed, "implementation").stage.deployment.profile.head_of(line["line_path"]), baton_head)
        from baton_v12.integration import driver
        self.assertIsNone(driver.publication_for_attempt(control, attempt_id=attempt))
        from tools import job_observation
        view = status(job, composed, observed_at=fixtures.NOW)["jobs"][0]
        self.assertEqual(job_observation.job_view({'observed_at': fixtures.NOW}, view)["headline"], "CANCELLED")
        self.assertEqual(model_attribution.assessment_of(control, attempt), account)
        self.assertEqual(intake.intake_receipt_of(control, attempt), receipt)
        self.assertEqual(frozen_output_of(control, attempt), frozen)
        self.assertEqual(review_cycles.verdict_of(control, prior["verdict_id"]), verdict)
        # Retirement must not manufacture the successful integration that the
        # dependent Job requires, including after owner settlement released capacity.
        self.assertEqual((submission.job_of(job, "job-b"), submission.stages_of(job, "job-b")), other_before)
        self.assertEqual({a["custody_locator"]: {str(p.relative_to(a["custody_locator"][7:])): p.read_bytes()
            for p in Path(a["custody_locator"][7:]).rglob("*") if p.is_file()} for a in receipt["artifacts"]}, artifact_bytes)
        original_settlement = ending.settlement_of(job, alloc["stage_id"], alloc["episode"])
        restart()
        # D-o: an exact cancel-job replay after the restart answers the one
        # committed request and leaves shutdown complete, not ending-in-progress.
        first = cancellation.requests_of(job)
        cancellation.request(job, job_id=job_id, reason="retire failed correction")
        self.assertEqual(cancellation.requests_of(job), first)
        sweep(job, composed, now=fixtures.NOW)
        self.assertEqual(cancel_status()["shutdown"], "complete")
        self.assertEqual(ending.settlement_of(job, alloc["stage_id"], alloc["episode"]), original_settlement)
        self.assertEqual(self.engine.starts, starts)
        self.assertEqual(self.invocations, turns)
        return
    restart()
    for _ in range(2):
        report = sweep(job, composed, now=fixtures.NOW)
        self.assertIn("inventory unavailable", str(report["spoken"]))
        self.assertEqual(review_cycles.writer_of(control, writer)["state"], "active")
        self.assertFalse(tokens.token_of(control, domain, gen)["returned"])
        self.assertEqual(scheduler.allocation_of(job, attempt)["allocation_state"], "reserved")
        self.assertEqual(cancel_status()["targets"][0]["state"], "ending-in-progress")
        restart()
    uncertain = False
    if safety:
        from baton_v12.job_manager import review_driver
        from baton_v12.worker_manager import answered_recovery
        from baton_v12.worker_manager.oci import OciAdapter
        from tests.tools.test_stage_execution import InventoryEngine
        line = review_cycles.line_of(control, verdict["line_id"])
        root = Path(line["line_path"])

        def refused(words):
            for _ in range(2):
                report = sweep(job, composed, now=fixtures.NOW)
                self.assertIn(words, str(report["spoken"]))
                self.assertEqual(review_cycles.writer_of(control, writer)["state"], "active")
                self.assertFalse(tokens.token_of(control, domain, gen)["returned"])
                self.assertEqual(scheduler.allocation_of(job, attempt)["allocation_state"], "reserved")
                self.assertIsNone(ending.settlement_of(job, alloc["stage_id"], alloc["episode"]))

        for runtime_state in ("running", "uncertain", "quiescent"):
            with self.subTest(runtime=runtime_state), mock.patch.object(OciAdapter, "observe", return_value={"state": runtime_state, "why": "synthetic contradictory observation"}):
                refused("runtime is not positively stopped")
        impl_stage = self.worker_of(composed, "implementation").stage
        actual_end, allocation_of = impl_stage.end, scheduler.allocation_of
        def wrong_allocation(*args, **kw):
            def allocated(store, identity):
                value = allocation_of(store, identity)
                return dict(value, episode=999) if identity == attempt else value
            with mock.patch.object(scheduler, "allocation_of", side_effect=allocated):
                return actual_end(*args, **kw)
        with mock.patch.object(impl_stage, "end", side_effect=wrong_allocation):
            refused("requires its original reserved allocation")
        for mount in ({"Type": "bind", "Source": str(root), "RW": True},
                      {"Type": "bind", "Source": str(root), "RW": None}):
            with self.subTest(mount=mount):
                engine = InventoryEngine(self.engine, {"a" * 64: [mount]})
                actual = OciAdapter.prove_no_writable_mount
                def inventory(adapter, path):
                    with mock.patch.object(adapter, "run", engine):
                        return actual(adapter, path)
                with mock.patch.object(OciAdapter, "prove_no_writable_mount", inventory):
                    refused("writable mount" if mount["RW"] else "unknown container mount access")
        with mock.patch.object(OciAdapter, "surviving_helpers", return_value=None):
            refused("cannot exclude surviving custody writers")
        original_verified = answered_recovery.verified_unable_writer
        original_token = tokens.token_of
        @contextmanager
        def foreign_reservation(*args, **kwargs):
            def foreign(store, token_domain, generation):
                value = original_token(store, token_domain, generation)
                return dict(value, container="foreign-runtime") if token_domain == domain and generation == gen else value
            with mock.patch.object(tokens, "token_of", side_effect=foreign):
                with original_verified(*args, **kwargs):
                    yield
        with mock.patch.object(answered_recovery, "verified_unable_writer", foreign_reservation):
            refused("verified launch on its original reservation")
        actual_token = answered_recovery.unable_workspace_token
        def wrong_token(store, target):
            return dict(actual_token(store, target), revoked=True)
        with mock.patch.object(answered_recovery, "unable_workspace_token", side_effect=wrong_token):
            refused("no longer holds its workspace reservation")
        actual_retire = review_driver.retire_held_unable
        def wrong_identity(*args, **kw):
            return actual_retire(*args, **dict(kw, writer_id="wrong-writer"))
        with mock.patch.object(review_driver, "retire_held_unable", side_effect=wrong_identity):
            refused("does not own this implementation writer")
        # Same bytes through a foreign locator are not this receipt's custody.
        original_receipt = intake.intake_receipt_of
        def wrong_custody(store, target):
            value = copy.deepcopy(original_receipt(store, target))
            if target == attempt:
                value["artifacts"][0]["custody_locator"] += "-foreign"
            return value
        with mock.patch.object(review_driver, "intake_receipt_of", side_effect=wrong_custody):
            refused("custody receipt does not identify")
        envelope = root / "output.json"
        original_envelope = envelope.read_bytes()
        envelope.write_bytes(b"{}")
        refused("schema")
        envelope.write_bytes(original_envelope)
        # Change the format claim at the read boundary; the independently retained seal refuses it.
        original_load = review_driver.load_manifest
        # 06R: the claim's legacy base/head/transport are never read, so only
        # an undeclared member is refused.
        for changes, message in (({"extra": "unowned"}, "also carries extra"),):
            altered = copy.deepcopy(manifest)
            next(o for o in altered["outputs"] if o["type"] == "git-change-proposal")["result_metadata"]["baton.git-proposal/1"].update(changes)
            def altered_load(store, key, kind):
                return altered if key == frozen["manifest_digest"] else original_load(store, key, kind)
            with self.subTest(claim=changes), mock.patch.object(review_driver, "load_manifest", side_effect=altered_load):
                refused(message)
        restart()
    from baton_v12.contracts import ContractRefusal
    interrupted = ContractRefusal("unavailable", "transport", "simulated interruption before token return")
    if safety:
        before_cleanup = ContractRefusal("unavailable", "transport", "simulated interruption before cleanup")
        with mock.patch.object(intake, "finish_removed_cleanup", side_effect=before_cleanup):
            report = sweep(job, composed, now=fixtures.NOW)
        self.assertIn("simulated interruption before cleanup", str(report["spoken"]))
        self.assertEqual(review_cycles.writer_of(control, writer)["state"], "revoked")
        self.assertFalse(tokens.token_of(control, domain, gen)["returned"])
        self.assertIsNone(intake.cleanup_of(control, attempt_id=attempt, retention_policy_digest=self.config["retention_policy_digest"]))
        restart()
    with mock.patch.object(intake, "_released", side_effect=interrupted):
        report = sweep(job, composed, now=fixtures.NOW)
    self.assertIn("simulated interruption", str(report["spoken"]))
    self.assertIsNotNone(intake.cleanup_of(control, attempt_id=attempt, retention_policy_digest=self.config["retention_policy_digest"]))
    self.assertFalse(tokens.token_of(control, domain, gen)["returned"])
    self.assertEqual(scheduler.allocation_of(job, attempt)["allocation_state"], "reserved")
    self.assertIsNone(ending.settlement_of(job, alloc["stage_id"], alloc["episode"]))
    restart()
    for _ in range(2):
        report = sweep(job, composed, now=fixtures.NOW)
    settled = ending.settlement_of(job, alloc["stage_id"], alloc["episode"])
    self.assertIsNotNone(settled, report)
    cleanup = intake.cleanup_of(control, attempt_id=attempt, retention_policy_digest=self.config["retention_policy_digest"])
    self.assertIsNotNone(cleanup)
    self.assertTrue(tokens.token_of(control, domain, gen)["returned"])
    self.assertEqual(scheduler.allocation_of(job, attempt)["allocation_state"], "released")
    returned = control.operation_record(tokens._returned_id(domain, gen))
    self.assertEqual(returned["kind"], tokens.RETURNED_KIND)
    self.assertEqual(sum(v[1:3] == ["rm", "--volumes"] and v[-1] == row["runtime_id"] for v in self.engine.vectors), 0)
    self.assertFalse(any(v[1:3] == ["rm", "--force"] and v[-1] == row["runtime_id"] for v in self.engine.vectors))
    before = list(self.engine.vectors)
    restart()
    cancellation.request(job, job_id=job_id, reason="retire failed correction")
    sweep(job, composed, now=fixtures.NOW)
    self.assertFalse(any(v[1] in ("start", "rm") for v in self.engine.vectors[len(before):]))
    self.assertEqual(ending.settlement_of(job, alloc["stage_id"], alloc["episode"]), settled)
    self.assertEqual(intake.cleanup_of(control, attempt_id=attempt, retention_policy_digest=self.config["retention_policy_digest"]), cleanup)
    self.assertEqual(review_cycles.verdict_of(control, prior["verdict_id"]), verdict)
    self.assertEqual(diagnostic.read_bytes(), failure)
    self.assertEqual(control.operation_record(tokens._returned_id(domain, gen)), returned)
    self.assertEqual(review_cycles.line_of(control, verdict["line_id"])["current_checkpoint_id"], verdict["checkpoint_id"])
    snapshot = status(job, composed, observed_at=fixtures.NOW)["jobs"][0]["cancellation"]
    self.assertEqual(snapshot["shutdown"], "complete", snapshot["targets"])
    self.assertEqual(cancel_status(), snapshot)
    self.assertEqual(model_attribution.assessment_of(control, attempt), account)
    self.assertEqual(intake.intake_receipt_of(control, attempt), receipt)
    self.assertEqual(frozen_output_of(control, attempt), frozen)

    self.assertEqual((submission.job_of(job, "job-b"), submission.stages_of(job, "job-b")), other_before)
    self.assertEqual(self.engine.starts, starts)
    self.assertEqual(self.invocations, turns)
    self.assertEqual(review_cycles.writer_of(control, writer)["state"], "revoked")
    self.assertEqual({a["custody_locator"]: {str(p.relative_to(a["custody_locator"][7:])): p.read_bytes()
        for p in Path(a["custody_locator"][7:]).rglob("*") if p.is_file()} for a in receipt["artifacts"]}, artifact_bytes)
    from baton_v12.integration import driver
    self.assertIsNone(driver.publication_for_attempt(control, attempt_id=attempt))


def _admitted(control, attempt):
    """How many preparation windows this attempt has ever been admitted (ordinals)."""
    from baton_v12.worker_manager import workspaces
    count = 0
    while control.operation_record(workspaces._preparing_id(attempt, count + 1)) is not None:
        count += 1
    return count


def _signal_ended_claude(test, returncode=143, oom=None, stream=b"", reported=None, turned=True, installed=False):
    """Job 086 (D44): a fresh implementation whose fake Claude provider exits 143
    (SIGTERM) after a partial edit, on the owner-start fixture. Real owners; the
    provider and engine are this suite's simulations, never a live run. Job 0DG:
    `returncode=-9` is a child SIGKILL ended, as Python reports it. 0DF: `oom`
    (a bool) is what the simulated engine's inspection says of the container:
    `State.OOMKilled` and a 4 GiB `HostConfig.Memory`. 0DF r2: `stream` is what the
    simulated CLI writes to its stdout before its terminal (`reported`, the fake
    terminal's contributors, or none), and it writes the captured real Claude
    transcript into the HOME it was given, as the CLI does (`case.homes`). Job 0FE:
    with `turned` False the attempt is left RUNNING, its turn not yet taken (the
    caller takes it). With `installed` the instance lies in an installed instance's layout from its first write
    (`test_instance_export.INSTALLED_PLACES`), the container-side views and the admission fixture store outside it."""
    from tests.tools import test_owner_phase_start as owner_tests
    from tests.tools import test_instance_export
    base = providers.SelectedBase

    class Fixture(owner_tests.OwnerPhaseStart, base):
        turn = base.turn
        worker = base.worker
        PLACES = test_instance_export.INSTALLED_PLACES if installed else {}

        def provider(self, **operands):
            run = base.provider(self, **operands)

            def invoke(argv, **opts):
                if argv[0] == "claude" and argv != ["claude", "--version"]:
                    os.write(opts["stdout"], stream)
                    place = Path(opts["env"]["HOME"], ".claude", "projects", "-output")
                    place.mkdir(parents=True, exist_ok=True)
                    (place / (CLAUDE_REAL + ".jsonl")).write_bytes((TRANSCRIPTS / (CLAUDE_REAL + ".jsonl")).read_bytes())
                    self.homes.append(opts["env"]["HOME"])
                answer = run(argv, **opts)
                if argv[0] == "claude" and argv != ["claude", "--version"]:
                    return subprocess.CompletedProcess(argv, returncode)
                return answer
            return invoke

        def bootstrap_document(self):
            for stage in self.submission['jobs'][0]['stages']:
                stage['profile_digest'] = self.config['profile_digest']
            return super().bootstrap_document()

    case = Fixture('test_standalone_implementation_settlement')
    test.addCleanup(case.doCleanups)
    case.homes = []
    if installed:
        from tests.manager import disk_roots
        outside = case.outside_root = disk_roots.disk_backed_under(test)
        test.enterContext(mock.patch.object(fixtures, "ADMISSION_ROOM", outside))
    case.setUp()
    case.reported = reported
    real_engine = type(case.engine).__call__

    def filtered(engine, argv, **kwargs):
        if argv[1] == 'ps' and any(str(word).startswith('name=') for word in argv):
            return engine.answer(stdout='')
        answer = real_engine(engine, argv, **kwargs)
        if oom is not None and argv[1] == 'inspect' and argv[2:4] == ['--type', 'container'] and answer['status'] == 0:
            body = json.loads(answer['stdout'])
            for one in (body if type(body) is list else [body]):
                one['State']['OOMKilled'] = oom
                one['HostConfig'] = dict(one.get('HostConfig') or {}, Memory=4 << 30)
            answer = engine.answer(stdout=json.dumps(body))
        return answer
    case.enterContext(mock.patch.object(type(case.engine), '__call__', filtered))
    case.reconnect()
    case.drive(case.job, case.ops, 'implementation', 'waiting')
    attempt = case.only_attempt(case.ops, 'implementation')
    if turned:
        case.turn(case.control, 'implementation', attempt, case.mounted(case.ops, 'implementation', attempt),
                  edits={'harness.py': "print('partial work')\n"})
    return case, attempt


def _held_retry(test, *, prepared_failed, killed_after_preparation=False):
    """0E5 (Drift 2026-12-26, 01B): attempt 1's provider is killed (-9), the owner Starts a retry, and the retry never
    starts: with PREPARED_FAILED its preparation is refused on the -9 (SIMULATED as `test_a_run_failed_by_the_negative_
    exit_recovers_with_the_offered_start` does), with KILLED_AFTER_PREPARATION its preparation completes and the manager
    is killed at the start's preparation gate (SIMULATED: inside `workspaces.require_prepared`), else its launch call
    dies before any preparation (SIMULATED: the manager is killed inside `StageExecution.launch`). Answers (case,
    attempt 1, the retry), the stores closed."""
    from baton_v12.worker_manager import session_continuity, workspaces
    from tools import stage_execution

    class Raw:
        @staticmethod
        def exit_status(value):
            return value if type(value) is int else None

    def died(_self, _stage, _job):
        raise KeyboardInterrupt("SIMULATED: the manager is killed before preparing the retry")
    with contextlib.ExitStack() as patched:
        if prepared_failed:
            patched.enter_context(mock.patch("claude_agent._exit_status", Raw.exit_status))
            patched.enter_context(mock.patch.object(session_continuity, "exit_status", Raw.exit_status))
        case, attempt = _signal_ended_claude(test, returncode=-9)
        for _ in range(3):
            sweep(case.job, case.ops, now=fixtures.NOW)
        retry = case.select("implementation", "after-sigkill", "Continue after the provider was killed.")["attempt_id"]
        case.reconnect()
        if killed_after_preparation:
            def gate(_control, attempt_id, _roots, _what):
                raise KeyboardInterrupt("SIMULATED: the manager is killed after preparing " + attempt_id)
            patched.enter_context(mock.patch.object(workspaces, "require_prepared", gate))
        elif not prepared_failed:
            patched.enter_context(mock.patch.object(stage_execution.StageExecution, "launch", died))
        for _ in range(3):
            try:
                sweep(case.job, case.ops, now=fixtures.NOW)
            except KeyboardInterrupt:
                pass
    case.ops.close()
    return case, attempt, retry


def _room(case, attempt_id):
    """0F6: which prepared roots (`inputs`, `workspace`) of ATTEMPT_ID are on disk under CASE's workspace storage."""
    from baton_v12.worker_manager import workspaces
    home = os.path.join(workspaces.configured_workspace_storage(case.control).place, attempt_id)
    return [name for name in workspaces.ROOT_NAMES if os.path.isdir(os.path.join(home, name))]


def _cleanup_records(case, attempt_id):
    """0F6: the committed never-started cleanup records of ATTEMPT_ID (`intake.UNSTARTED_CLEANUP_KIND`)."""
    from baton_v12.records import read_rows
    from baton_v12.worker_manager import intake
    rows = read_rows(case.control._connection, "operations", columns=("kind", "result", "state"),
                     equal=(("kind", intake.UNSTARTED_CLEANUP_KIND),), order=("rowid",))
    return [dict(kind=kind, result=result) for kind, result, state in rows
            if state == "committed" and json.loads(result)["attempt_id"] == attempt_id]


def _installed(case, *words):
    """(exit status, output) of one installed command on CASE's instance, at the fixture's clock."""
    import io
    from contextlib import redirect_stderr, redirect_stdout
    from tools import job_manager, stack_command
    out = io.StringIO()
    with mock.patch.object(job_manager, "_utc_clock", return_value=lambda: fixtures.NOW), redirect_stdout(out), redirect_stderr(out):
        code = stack_command.main([*words, "--instance", case.places["instance"]])
    return code, out.getvalue()


def _printed(case, out, *needles, executable=None):
    """0E5 (review r2 C-d): the one command OUT prints holding every NEEDLE, run as printed (`_as_printed`). 0F6:
    EXECUTABLE, when given, is the exact executable the line must print instead of the instance's own (a refusal
    raised below the CLI prints the installed command's, `command_line.executable`). 0H7: otherwise its executable is
    the instance's installed command, or (a view run from source) the installed command's name."""
    import shlex
    from baton_v12 import command_line
    [line] = [line for line in out.splitlines() if all(needle in line for needle in needles)]
    if executable is None:
        start = line.find(case.places["command"])
        start = start if start >= 0 else line.index(command_line.COMMAND + " ")
    else:
        start = line.index(executable)
    return _as_printed(case, shlex.split(line[start:]), executable=executable)


def _as_printed(case, argv, *, executable=None, fills=None):
    """0E5 (review r2 C-c, C-d): one printed command ARGV run on CASE's instance: its own executable (`_printed`; 0F6:
    or exactly EXECUTABLE) and instance checked, each <placeholder> replaced by a fresh id. Job 0FE: FILLS, the values
    an owner gives a structured exit's named fills (its `<instance>`), are put in first. (exit status, output)."""
    import uuid
    from baton_v12 import command_line
    words = [(fills or {}).get(word, word) for word in argv]
    test = unittest.TestCase()
    if executable is None:
        test.assertIn(words[0], (case.places["command"], command_line.COMMAND))
    else:
        test.assertEqual(words[0], executable)
    test.assertEqual(words[words.index("--instance") + 1], case.places["instance"])
    del words[words.index("--instance"):words.index("--instance") + 2]
    return _installed(case, *[str(uuid.uuid4()) if word.startswith("<") and word.endswith(">") else word for word in words[1:]])


class ProviderSignalConclusion(unittest.TestCase):
    """Job 086 (D44, Drift Job 003): a provider killed mid-turn (exit 143,
    SIGTERM), its `unable` ending, and the conclude that followed it."""

    def conclude_reason(self, report):
        return [one["detail"]["message"] for one in report["spoken"] if one["act"] == "conclude"]

    def test_a_refused_conclude_spends_no_preparation_per_tick(self):
        """(2) The ending's window over a COMPLETED preparation was minted anew on
        every re-entry, so a conclude refused after its roots were mounted spent one
        ordinal per tick until the 64-preparation bound. SIMULATED refusal at the
        credential step, right after the mount: the ending's first re-entry opens
        one window and every later tick reuses it; a restarted manager opens at
        most one more, so the bound is never reached on this path."""
        from baton_v12.contracts import ContractRefusal
        from tools import single_worker
        case, attempt = _signal_ended_claude(self)
        launched = _admitted(case.control, attempt)
        self.assertEqual(launched, 1)

        def refused(*_args, **_named):
            raise ContractRefusal("refused", "precondition", "simulated refusal after the ending mounted its roots")
        counts = []
        with mock.patch.object(single_worker._SingleWorker, "_credential", refused):
            for tick in range(8):
                if tick == 4:
                    case.ops.close()
                    case.reconnect()
                report = sweep(case.job, case.ops, now=fixtures.NOW)
                self.assertEqual(self.conclude_reason(report), ["simulated refusal after the ending mounted its roots"])
                counts.append(_admitted(case.control, attempt))
        self.assertEqual(counts[:4], [launched + 1] * 4)
        self.assertEqual(len(set(counts[4:])), 1)
        self.assertLessEqual(counts[4], counts[3] + 1)
        # The ending then proceeds exactly as before, without another window.
        sweep(case.job, case.ops, now=fixtures.NOW)
        self.assertEqual(_admitted(case.control, attempt), counts[-1])
        self.assertEqual(model_attribution.assessment_of(case.control, attempt)["cause"], "model-attribution-missing")

    def test_only_the_holders_own_completed_window_is_reused(self):
        """Negative: reuse is not a bypass. Every exclusion is still asked of the
        holder, and a caller presenting no capability (a capability cannot be
        composed) is minted a new window, as before."""
        from baton_v12.contracts import ContractRefusal
        from baton_v12.worker_manager import workspaces
        case, attempt = _signal_ended_claude(self)
        what = "preparing attempt " + attempt + "'s roots"
        held = workspaces.admit_preparation(case.control, attempt, what, attempt)
        self.assertEqual(_admitted(case.control, attempt), 2)
        self.assertIs(workspaces.admit_preparation(case.control, attempt, what, attempt, holding=held), held)
        self.assertEqual(_admitted(case.control, attempt), 2)
        refusal = ContractRefusal("refused", "precondition", "simulated offered material")
        with mock.patch.object(workspaces, "_offered_material_refusal", return_value=refusal):
            with self.assertRaisesRegex(ContractRefusal, "simulated offered material"):
                workspaces.admit_preparation(case.control, attempt, what, attempt, holding=held)
        fresh = workspaces.admit_preparation(case.control, attempt, what, attempt)
        self.assertIsNot(fresh, held)
        self.assertEqual(_admitted(case.control, attempt), 3)

    def test_a_signal_ended_provider_is_named_by_its_exit_and_its_work_is_located(self):
        """(3) and (4): status names `provider exited 143 (SIGTERM)` as the cause,
        never the bound beside it, offers the retry, and says where the unable
        turn's work is kept."""
        from baton_v12.job_manager import status
        from tools import job_observation
        case, attempt = _signal_ended_claude(self)
        for _ in range(3):
            sweep(case.job, case.ops, now=fixtures.NOW)
        failure = model_attribution.provider_failure(case.control, attempt)
        self.assertEqual({key: failure[key] for key in ("kind", "detail")},
                         {"kind": "provider exited 143 (SIGTERM)", "detail": "provider exited 143 (SIGTERM)"})
        # 0BU: and the manager's words that read its raw error.
        self.assertEqual(failure["raw_error"][4:], ["--attempt", attempt, "read", "--stream", "provider.stdout", "--text"])
        self.assertEqual(model_attribution.hold_refusal(case.control, attempt),
                         "provider failure: provider exited 143 (SIGTERM) is not acceptable work; retry the phase")
        document = status(case.job, case.ops, observed_at=fixtures.NOW)
        job = document["jobs"][0]
        stage = job["stages"][0]
        self.assertEqual(stage["runtime"]["provider_failure"], "provider exited 143 (SIGTERM)")
        kept = stage["runtime"]["kept_work"]
        self.assertTrue(os.path.isdir(kept["repository"]), kept)
        # (4) the COLLECTED patch, by its own path in the attempt's custody.
        self.assertTrue(kept["patch"].endswith("/proposal/change.patch"), kept)
        self.assertIn("harness.py", Path(kept["patch"]).read_text())
        self.assertIn("partial work kept: collected patch " + kept["patch"], job_observation._ordinary_reason(stage, stage["state"]))
        view = job_observation.job_view(document, job)
        self.assertTrue(any(one.startswith("conclude: provider failure: provider exited 143 (SIGTERM); raw error: ")
                            for one in view["wait_reasons"]), view["wait_reasons"])
        self.assertNotIn("bound", " ".join(view["wait_reasons"]))
        declared = job_observation._declared_ending(stage)
        self.assertIn("provider exited 143 (SIGTERM)", declared)
        self.assertLess(declared.index("provider exited 143"), declared.index("provider bound"))
        actions = job_observation.decision_actions(job, view["phases"])
        # 0BB: the held attempt's exits, each the installed command's argv: 0E5 settle-attempt, Start, then cancel this Run.
        self.assertEqual([one["command"].split()[1:3] for one in actions],
                         [["run", "settle-attempt"], ["run", "start-phase"], ["job", "cancel"]], actions)
        self.assertIn("provider exited 143 (SIGTERM)", actions[0]["reason"])

    def test_an_owner_start_after_a_provider_sigkill_starts_the_next_attempt(self):
        """Job 0DG (Drift 01B): the provider was killed (`-9`, SIGKILL); the Run's
        DECISION offers the owner Start, and the attempt it creates starts rather
        than failing the Run because a negative exit reached a canonical record."""
        from baton_v12.job_manager import episodes, status
        from tools import job_observation
        case, attempt = _signal_ended_claude(self, returncode=-9)
        for _ in range(3):
            sweep(case.job, case.ops, now=fixtures.NOW)
        from baton_v12.worker_manager import session_continuity
        failure = model_attribution.provider_failure(case.control, attempt)
        # One recorded form: the shell's 128+N, in the canonical settled session record too.
        self.assertEqual(failure["kind"], "provider exited 137 (SIGKILL)")
        self.assertEqual([one["status"] for one in session_continuity.settled_of(case.control, attempt)["invocations"]], [137])
        document = status(case.job, case.ops, observed_at=fixtures.NOW)
        job = document["jobs"][0]
        view = job_observation.job_view(document, job)
        actions = job_observation.decision_actions(job, view["phases"])
        # 0E5: settle-attempt (keeping the kept work for a later Start) is offered first, Start beside it.
        self.assertEqual([one["command"].split()[1:3] for one in actions[:2]], [["run", "settle-attempt"], ["run", "start-phase"]], actions)
        chosen = case.select("implementation", "after-sigkill", "Continue after the provider was killed.")
        successor = chosen["attempt_id"]
        self.assertNotEqual(successor, attempt)
        case.reconnect()
        case.drive(case.job, case.ops, "implementation", "waiting")
        self.assertEqual(episodes.live_of(case.job, case.JOB_ID + "/implementation")["attempt_id"], successor)
        stage = status(case.job, case.ops, observed_at=fixtures.NOW)["jobs"][0]["stages"][0]
        self.assertNotIn("negative", json.dumps(stage))
        self.assertNotEqual(stage["state"], "failed", stage)

    def test_a_sigkill_at_the_container_memory_limit_names_the_limit_and_the_raise(self):
        """0DF (Drift 02R): Docker reports the container's OOM kill, so the SIGKILL
        reads as the memory limit with its size, and the owner's exits raise the
        phase's memory (`job set-resources --memory`) before the Start."""
        from baton_v12.job_manager import status
        from tools import job_observation
        case, attempt = _signal_ended_claude(self, returncode=-9, oom=True)
        for _ in range(3):
            sweep(case.job, case.ops, now=fixtures.NOW)
        said = "provider exited 137 (SIGKILL): killed by the container memory limit (4 GiB)"
        failure = model_attribution.provider_failure(case.control, attempt)
        self.assertEqual((failure["kind"], failure["memory_limit"]), (said, 4 << 30))
        document = status(case.job, case.ops, observed_at=fixtures.NOW)
        job = document["jobs"][0]
        stage = job["stages"][0]
        self.assertEqual(stage["runtime"]["provider_failure"], said)
        self.assertIn(said, job_observation._declared_ending(stage))
        view = job_observation.job_view(document, job)
        actions = job_observation.decision_actions(job, view["phases"])
        self.assertEqual([one["command"].split()[1:3] for one in actions],
                         [["job", "set-resources"], ["run", "start-phase"], ["job", "cancel"]], actions)
        self.assertIn("--memory 'implementation=<size>'", actions[0]["command"])
        self.assertIn("killed by the container memory limit", actions[0]["reason"])

    def test_a_sigkill_neither_baton_nor_the_memory_limit_sent_says_so(self):
        """0DF: Docker reports NO OOM kill and Baton ordered no stop: the SIGKILL
        says plainly it came from neither, and the exits stay the ordinary retry."""
        from baton_v12.job_manager import status
        from tools import job_observation
        case, attempt = _signal_ended_claude(self, returncode=-9, oom=False)
        for _ in range(3):
            sweep(case.job, case.ops, now=fixtures.NOW)
        failure = model_attribution.provider_failure(case.control, attempt)
        self.assertEqual(failure["kind"], "provider exited 137 (SIGKILL): not sent by Baton and not the container memory "
                                          "limit (Docker reports no OOM kill)")
        self.assertNotIn("memory_limit", failure)
        document = status(case.job, case.ops, observed_at=fixtures.NOW)
        job = document["jobs"][0]
        # 0E5: the stopped attempt's recorded custody is unsettled (allocation still reserved, cleanup not done), so
        # settle-attempt comes first, then the ordinary retry and cancel.
        stage = job["stages"][0]
        self.assertEqual(stage["runtime"]["execution_runtime"], "quiescent")
        self.assertEqual(stage["allocation"]["allocation_state"], "reserved")
        self.assertNotIn(stage["runtime"].get("cleanup"), ("complete", "retained"))
        actions = job_observation.decision_actions(job, job_observation.job_view(document, job)["phases"])
        self.assertEqual([one["command"].split()[1:3] for one in actions],
                         [["run", "settle-attempt"], ["run", "start-phase"], ["job", "cancel"]], actions)

    def test_a_streaming_turn_keeps_every_event_and_the_terminal_record_alone_in_stdout(self):
        """0DF r2, through the provider boundary: the real adapter entered by `baton_worker` runs its production
        stream-json argv, the scripted CLI replays a stream (SIMULATED envelope around the captured transcript's
        messages, `_stream_replay`) then its terminal record, and the attempt's logs hold the whole stream in
        `provider.stream` and exactly the terminal line in `provider.stdout`."""
        self.assertGreater(STREAM.count(b'"type": "assistant"'), 0, "the replay carries the captured assistant messages")
        from baton_v12.worker_manager import attempt_logs
        from tests.manager import provider_fixtures as fake
        case, attempt = _signal_ended_claude(self, returncode=0, stream=STREAM, reported=["fixture-reported"])
        self.assertIn(["--output-format", "stream-json", "--verbose"],
                      [argv[3:6] for argv in case.invocations if argv != ["claude", "--version"]])
        logs = attempt_logs.AttemptLogs(root=model_attribution.selection_of(case.control, attempt)["logs_root"], attempt_id=attempt)
        terminal = fake.terminal("fixture-reported")
        self.assertEqual(attempt_logs.read(logs, "provider.stream")["text"].encode(), STREAM + terminal)
        self.assertEqual(attempt_logs.read(logs, "provider.stdout")["text"].encode(), terminal + b"\n")

    def test_a_killed_streaming_turn_keeps_its_events_and_its_transcript_stays_home(self):
        """0DF r2, through the provider boundary (the SIMULATED replay `_stream_replay`, no terminal record):
        a SIGKILLed turn's events are in `provider.stream`, nothing is
        invented in stdout, the raw-error exit reads the stream, and the captured transcript the CLI wrote stays in
        the retained HOME -- it is never copied into the attempt's logs (DESIGN transcript rule, SEC-3)."""
        from baton_v12.worker_manager import attempt_logs
        case, attempt = _signal_ended_claude(self, returncode=-9, stream=STREAM)
        for _ in range(3):
            sweep(case.job, case.ops, now=fixtures.NOW)
        logs = attempt_logs.AttemptLogs(root=model_attribution.selection_of(case.control, attempt)["logs_root"], attempt_id=attempt)
        self.assertEqual(attempt_logs.read(logs, "provider.stream")["text"].encode(), STREAM)
        self.assertEqual(attempt_logs.read(logs, "provider.stdout")["text"], "")
        self.assertEqual(attempt_logs.locators(logs)["native"]["entries"], [])
        self.assertTrue(case.homes and Path(case.homes[-1], ".claude", "projects", "-output", CLAUDE_REAL + ".jsonl").is_file())
        failure = model_attribution.provider_failure(case.control, attempt)
        self.assertEqual(failure["raw_error"][-3:], ["--stream", "provider.stream", "--text"])

    def test_only_a_sigkill_is_read_against_the_memory_limit(self):
        """0DF near miss: Docker reports an OOM kill, but the provider ended on SIGTERM -- the memory limit
        sends SIGKILL, so the text stays the signal's and no raise is offered."""
        case, attempt = _signal_ended_claude(self, returncode=143, oom=True)
        for _ in range(3):
            sweep(case.job, case.ops, now=fixtures.NOW)
        failure = model_attribution.provider_failure(case.control, attempt)
        self.assertEqual(failure["kind"], "provider exited 143 (SIGTERM)")
        self.assertNotIn("memory_limit", failure)
        self.assertEqual(model_attribution.memory_of(case.control, attempt), {"oom_killed": True, "memory_bytes": 4 << 30})

    def test_a_sigkill_held_attempt_under_prepare_stop_is_settled_now_and_started_after_the_move(self):
        """Job 0E5 (Drift 2026-12-26, Job 02R): under an open prepare-stop the deploy refused a SIGKILL-held attempt
        offering only Start (which the old runtime fails) and cancel (which loses the kept work). Now status, decisions
        and the refusal offer settle-attempt; the refusal says "settle now, start after the move" with Start after the
        resumes; after the owner's settle-attempt the guard accepts, and Start is still offered. Real owners; the
        provider (killed, -9) and the engine are this suite's simulations."""
        import io
        from contextlib import redirect_stdout
        from baton_v12.job_manager import status
        from tools import instance, job_manager, job_observation, job_status, runtime_upgrade, stack_command
        case, attempt = _signal_ended_claude(self, returncode=-9)
        for _ in range(3):
            sweep(case.job, case.ops, now=fixtures.NOW)
        selector = case.places["instance"]
        document = status(case.job, case.ops, observed_at=fixtures.NOW)
        job = document["jobs"][0]
        actions = job_observation.decision_actions(job, job_observation.job_view(document, job)["phases"])
        self.assertEqual([one["command"].split()[1:3] for one in actions],
                         [["run", "settle-attempt"], ["run", "start-phase"], ["job", "cancel"]], actions)
        self.assertIn(job_observation.SETTLE_KEEPS, actions[0]["reason"])
        case.ops.close()
        with mock.patch.object(job_manager, "_utc_clock", return_value=lambda: fixtures.NOW), redirect_stdout(io.StringIO()):
            self.assertEqual(stack_command.main(["instance", "prepare-stop", "--instance", selector, "--request-id", "stop",
                                                 "--reason", "deploy"]), 0)
        held = instance.read(selector)
        # The deploy's own guard (`release.deploy`: `unresolved`, then `settle_refusal`) over the status read.
        found = job_status.read(instance.settings(held))
        self.assertTrue(runtime_upgrade.unresolved(found))
        # 0E5 DEPLOY RULE, negative: an attempt whose runtime started (a container, host custody) is host state; the
        # deploy's classifier never carries it, and the refusal keeps its exits.
        self.assertTrue(runtime_upgrade.unresolved(found, carried=runtime_upgrade.carried_reader(held)))
        self.assertEqual(runtime_upgrade.carried(found, carried=runtime_upgrade.carried_reader(held)), [])
        said, order = runtime_upgrade.settle_refusal(found, instance.layout(held["destination"]), why="Nothing was stopped.",
                                                     again=[(["just", "deploy"], "then run this deploy again")],
                                                     carried=runtime_upgrade.carried_reader(held))
        self.assertIn("execution stop epoch 1 is open (prepare-stop); held for the owner's decision: ", said)
        self.assertIn("; " + runtime_upgrade.SETTLE_NOW + ")", said)
        self.assertIn(', resume, then start each phase marked "' + runtime_upgrade.SETTLE_NOW + '".', said)
        self.assertEqual([one["label"].split(" Job ")[0] for one in order],
                         ["2. Settle", "2. Cancel", "3. Again", "4. Resume execution", "5. Start"])
        settle, start = order[0]["command"], order[-1]["command"]
        self.assertEqual(settle[1:6], ["run", "settle-attempt", "job-a", "--instance", selector])
        self.assertEqual(settle[settle.index("--attempt") + 1], attempt)
        self.assertEqual(start[1:3], ["run", "start-phase"])
        self.assertTrue(order[-1]["text"].startswith("after the move: "), order[-1])
        # The owner settles (the printed command, its request id filled), and the guard then accepts the deploy.
        case.settle_exact(attempt, phase="implementation", operation="settle-before-deploy")
        settled = job_status.read(instance.settings(held))
        self.assertEqual(runtime_upgrade.unresolved(settled), [])
        # Start after the move: what is left to do is Start (or cancel), never another settle.
        job = settled["jobs"][0]
        actions = job_observation.decision_actions(job, job_observation.job_view(settled, job)["phases"])
        self.assertEqual([one["command"].split()[1:3] for one in actions], [["run", "start-phase"], ["job", "cancel"]], actions)

    def test_a_resume_over_a_pending_dispatch_intent_names_it_and_its_exit(self):
        """Job 0E5 (Drift 2026-12-26): `instance resume-execution --epoch 7` refused "dispatch effects require
        reconciliation before execution resume" naming nothing. Now the refusal names each pending
        instance.dispatch-intent (action, Job, attempt, phase) with its settle-attempt and the resume again; after
        that settle the resume reconciles the intent and succeeds. SIMULATED: the launch call's recorded end is lost
        (as a manager killed mid-call leaves it); the provider (killed, -9) and engine are this suite's simulations."""
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from baton_v12.job_manager import admission_drain
        from tools import job_manager, stack_command
        end = admission_drain.end_effect

        def lost(store, intent):
            if intent["action"] != "launch":
                return end(store, intent)
        with mock.patch.object(admission_drain, "end_effect", side_effect=lost):
            case, attempt = _signal_ended_claude(self, returncode=-9)
            for _ in range(3):
                sweep(case.job, case.ops, now=fixtures.NOW)
        self.assertEqual([(one["action"], one["attempt_id"]) for one in admission_drain.pending_effects(case.job)],
                         [("launch", attempt)])
        case.ops.close()
        selector = case.places["instance"]

        def control(*words):
            out = io.StringIO()
            with mock.patch.object(job_manager, "_utc_clock", return_value=lambda: fixtures.NOW), \
                    redirect_stdout(out), redirect_stderr(out):
                code = stack_command.main(["instance", *words, "--instance", selector])
            return code, out.getvalue()
        self.assertEqual(control("prepare-stop", "--request-id", "stop", "--reason", "deploy")[0], 0)
        code, said = control("resume-execution", "--request-id", "resume", "--epoch", "1")
        self.assertEqual(code, 2, said)
        # Review r1: the Run is named as the Run, beside its Job and phase.
        self.assertIn(admission_drain.PENDING_EFFECTS + "; each has no recorded end: launch of attempt " + attempt
                      + " of Run job-a (Job ", said)
        self.assertIn("), phase implementation. Settle each attempt", said)
        command = case.places["command"]
        self.assertIn(" run settle-attempt job-a --phase implementation --attempt " + attempt + " --instance " + selector
                      + " --request-id ", said)
        # Review r2 #2: the retry carries a FRESH request id (the refused one is answered), runnable as printed.
        import re
        [fresh] = re.findall(re.escape(command) + r" instance resume-execution --request-id (\S+) --epoch 1 --instance "
                             + re.escape(selector), said)
        self.assertNotEqual(fresh, "resume")
        # The serving manager's answer to a queued request ends with the same retry, under its own fresh id.
        from tools import admission_control, instance as instances, project_catalog
        held = instances.read(selector)
        admission_drain.request_resume_execution(case.job, project_catalog._authenticate(held, selector),
                                                 operation_id="served", instance_id=held["authority_uuid"], epoch=1)
        admission_control.answer_lossless_requests(case.job, case.control, resume=True)
        [served] = [one for one in admission_drain._records(case.job._connection, "instance.execution-resume-answer")
                    if one["operation_id"] == "served"]
        again = served["exits"][-1]
        self.assertEqual((again["label"], again["command"][1:3]), ("Again", ["instance", "resume-execution"]))
        self.assertNotIn(again["command"][again["command"].index("--request-id") + 1], ("served", fresh))
        # Near miss: a resume under the wrong epoch still refuses on the epoch, never by reconciling anything.
        self.assertIn("is not open; the open one is 1", control("resume-execution", "--request-id", "other", "--epoch", "2")[1])
        case.settle_exact(attempt, phase="implementation", operation="settle-before-resume")
        code, said = control("resume-execution", "--request-id", fresh, "--epoch", "1")
        self.assertEqual(code, 0, said)
        self.assertEqual(admission_drain.pending_effects(case.job), [])
        self.assertIsNone(admission_drain.execution_state(case.job)["open"])

    def guard(self, case, *, installed=None):
        """The status read and the deploy guard's answer over it (`release.deploy`: `unresolved`, `settle_refusal`).
        INSTALLED_LEGACY: the read as an installed runtime from before this change publishes it -- review r2 C-d: `release.deploy`
        reads the INSTALLED runtime's status, whose drain-status safety carries its blockers only, no `attempts`."""
        from tools import instance, job_status, runtime_upgrade
        held = instance.read(case.places["instance"])
        found = job_status.read(instance.settings(held))
        if installed == INSTALLED_LEGACY:
            del found["admission_control"]["safety"]["attempts"]
        said, order = runtime_upgrade.settle_refusal(found, instance.layout(held["destination"]), why="Nothing was stopped.",
                                                     again=[(["just", "deploy"], "then run this deploy again")])
        return found, runtime_upgrade.unresolved(found), said, order

    def deployed_from_legacy(self, case, retry):
        """0E5 DEPLOY RULE (owner 2026-12-26; review r5): a deploy over an INSTALLED_LEGACY read (its drain-status
        safety: blockers only, no `attempts`) that replaces the runtime AND the worker's image carries RETRY, which
        holds only records: both checks (`runtime_upgrade._quiet`'s `carry`, the worker image and adapter
        `check_settled`) classify it through the one records-only function and journal it once. The new runtime's
        first start settles it: killed after the settlement's custody committed and before its receipt (a restart),
        the next start resumes from what is committed and settles it, a third replays -- exactly once. SIMULATED: the
        kill (an exception where its launch effects end); every check, journal and settlement is the real code path.
        Answers the status read after the resume."""
        import io
        from baton_v12.job_manager import owner_settlement, scheduler
        from baton_v12.worker_manager import attempts
        from tools import adapter_policy_upgrade, instance, job_status, runtime_upgrade, stack
        held = instance.read(case.places["instance"])
        found = job_status.read(instance.settings(held))
        del found["admission_control"]["safety"]["attempts"]
        reader = runtime_upgrade.carried_reader(held)
        self.assertTrue(runtime_upgrade.unresolved(found), "without the rule this deploy refused")
        self.assertEqual(runtime_upgrade.unresolved(found, carried=reader), [])
        worker = scheduler.allocation_of(case.job, retry)["worker_id"]
        adapter_policy_upgrade.check_settled(found, {"workers": [{"worker": worker}]}, held)
        # The upgrade succeeded (SIMULATED: its success step, `carry`, for the runtime and the worker's image).
        moved = runtime_upgrade.carry(held, found, by="upgrade-runtime", reader=reader, worker_ids=[None, worker])
        runtime_upgrade.carry(held, found, by="worker-image-upgrade", reader=reader, worker_ids=[worker])
        self.assertEqual([one["attempt_id"] for one in moved], [retry])
        journal = Path(held["destination"], runtime_upgrade.CARRIED_JOURNAL).read_text().splitlines()
        self.assertEqual([(json.loads(one)["attempt_id"], json.loads(one)["by"]) for one in journal], [(retry, "upgrade-runtime")])
        configuration = json.loads(Path(held["deployment"]).read_text())
        operands = dict(job_id="job-a", phase="implementation", attempt_id=retry,
                        operation_id=runtime_upgrade.carried_operation(retry))

        def first_start():
            out = io.StringIO()
            return runtime_upgrade.settle_carried(configuration, case.job, case.control, clock=lambda: fixtures.NOW,
                                                  stream=out), out.getvalue()
        # A restart: the first start was killed after the settlement committed the attempt's custody and capacity,
        # before its launch effects ended and its receipt; it says so, with the settle that repeats it.
        from baton_v12.job_manager import admission_drain
        with mock.patch.object(admission_drain, "settle_failed_launches", side_effect=RuntimeError("killed")):
            done, said = first_start()
        self.assertEqual(done, [(retry, "refused")])
        self.assertTrue(said.startswith(stack.FIRST_START + "not settled carried attempt " + retry
                                        + " of Run job-a, phase implementation: RuntimeError: killed\n"), said)
        self.assertIn(" run settle-attempt job-a --phase implementation --attempt " + retry, said)
        self.assertTrue(all(line.startswith(stack.FIRST_START) for line in said.splitlines()))
        self.assertEqual(attempts.attempt_runtime_of(case.control, retry)["cleanup"], "complete")
        self.assertIsNone(case.job.operation_record(owner_settlement.identity(operands)))
        # 0EB: its custody committed, the same request resumes it (`resuming`); the classifier still carries it.
        self.assertTrue(owner_settlement.records_only(case.control, retry))
        self.assertTrue(owner_settlement.resuming(case.job, operands))
        # The next start, through `instance start` itself: it settles the attempt and lists it on its own output.
        settled = ("settled    carried attempt " + retry + " of Run job-a, phase implementation (never started), at "
                   "this runtime's first start\n")
        said = self.started(case, held, configuration)
        self.assertEqual(said.count(settled), 1, said)
        self.assertLess(said.index("ready:"), said.index(settled))
        self.assertEqual(scheduler.allocation_of(case.job, retry)["allocation_state"], "released")
        # Restarted again: settled once, replayed silently.
        said = self.started(case, held, configuration)
        self.assertIn("ready:", said)
        self.assertNotIn("carried attempt", said)
        self.assertIsNotNone(case.job.operation_record(owner_settlement.identity(operands)))
        found = job_status.read(instance.settings(held))
        self.assertEqual(found["admission_control"]["safety"]["blockers"], [])
        self.assertEqual(_installed(case, "instance", "resume-execution", "--request-id", "resume", "--epoch", "1")[0], 0)
        return found

    def started(self, case, held, configuration, engine_run=None, compose=None):
        """`instance start` (`stack.start`, the real lifecycle lock and readiness gate) of HELD, answering its output.
        SIMULATED: the manager process -- a sleeping process stands for it, and a thread does what `job_manager
        serve` does after composing: acknowledge, then its first-start passes over its own store handles, into its
        log -- with ENGINE_RUN (the composition's engine runner) the interrupted attempts' (`force_stop.first_start`)
        and each pool worker's image (`job_manager._ImageRecheck.first`), then the carried settlements
        (`runtime_upgrade.first_start`); the publisher's snapshot. The lock, the settlement and `start` are real. Its processes are then gone, so the next call is a restart.
        COMPOSE(store, control): the manager's composition, run as `job_manager serve` runs its factory -- over its own
        store handles BEFORE its acknowledgement (Job 0JL), so a composition that refuses is a start that never
        acknowledges."""
        import datetime
        import io
        import threading
        import time
        from baton_v12.job_manager import JobStore
        from baton_v12.worker_manager import ControlStore
        from baton_v12 import instance_paths
        from tools import instance, runtime_upgrade, stack
        state, children, threads = Path(held["state"]), [], []
        # Rule B (Job 0EI slice 6): the manager reads its deployment joined with its own `D`, as `job_manager serve`.
        configuration = instance_paths.loaded(configuration, os.path.dirname(os.path.abspath(held["deployment"])))

        def manager(log, named):
            with open(log, "a") as writing:
                if compose is None:
                    writing.write(stack.SERVING_ACKNOWLEDGEMENT + repr(named) + "\n")
                    writing.flush()
                with JobStore.open(held["job_store"], authority_uuid=held["authority_uuid"], incarnation="serving",
                                   clock=lambda: fixtures.NOW) as store, \
                        ControlStore.open(held["control_store"], incarnation="serving", clock=lambda: fixtures.NOW) as control:
                    if compose is not None:
                        compose(store, control)
                        writing.write(stack.SERVING_ACKNOWLEDGEMENT + repr(named) + "\n")
                        writing.flush()
                    if engine_run is not None:
                        from tools import force_stop
                        force_stop.first_start(control, run=engine_run, stream=writing, places=instance.layout(
                            str(state.parent)))
                        # 0G3: then each pool worker's image, as `job_manager serve` asks after its force-stop pass.
                        from types import SimpleNamespace
                        from tools import job_manager
                        job_manager._ImageRecheck(store, lambda: SimpleNamespace(configuration=configuration, deployment=(
                            SimpleNamespace(_engine_run=engine_run)))).first(writing)
                    runtime_upgrade.first_start(configuration, store, control, clock=lambda: fixtures.NOW, stream=writing)

        def spawn(root, name, argv, environ, extra=None):
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            children.append(child)
            place = stack.log_path(root, name)
            record = dict({"schema": stack.SCHEMA, "name": name, "pid": child.pid, "started_at": stack.started_at(child.pid),
                           "argv": argv, "log_from": place.stat().st_size if place.exists() else 0, "log": str(place)},
                          **(extra or {}))
            stack.write_record(root, name, record)
            if name == stack.MANAGER:
                threads.append(threading.Thread(target=manager, args=(str(place), argv[argv.index("--incarnation") + 1])))
                threads[-1].start()
            else:
                observed = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
                stack.snapshot_path(root).write_text(json.dumps({"schema": stack.STATUS_SCHEMA, "canonical": True,
                                                                 "incarnation": "fixture", "observed_at": observed, "jobs": []}))
            return record
        out = io.StringIO()
        try:
            with mock.patch.object(stack, "_spawn", spawn):
                self.assertEqual(stack.start(state, instance.settings(held), stream=out, ready_seconds=20,
                                             sleep=lambda _: time.sleep(0.02)), 0, out.getvalue())
        finally:
            for one in threads:
                one.join(60)
            for child in children:
                child.kill()
                child.wait(5)
        return out.getvalue()

    def test_a_legacy_deploy_carries_a_preparation_failed_retry_and_the_first_start_settles_it_keeping_the_edit(self):
        """0E5 DEPLOY RULE (a): a retry whose preparation failed (never prepared on the host) under an open stop is
        carried by a deploy from an installed runtime from before this change and settled at the new runtime's first start; the owner's Start after the
        resume keeps the killed writer's earlier edit."""
        from baton_v12.job_manager import episodes
        case, attempt, retry = _held_retry(self, prepared_failed=True)
        self.assertEqual(_installed(case, "instance", "prepare-stop", "--request-id", "stop", "--reason", "deploy")[0], 0)
        self.deployed_from_legacy(case, retry)
        chosen = case.select("implementation", "after-the-move", "Continue after the deploy.")["attempt_id"]
        self.assertNotIn(chosen, (attempt, retry))
        case.reconnect()
        case.drive(case.job, case.ops, "implementation", "waiting")
        self.assertEqual(episodes.live_of(case.job, case.JOB_ID + "/implementation")["attempt_id"], chosen)
        workspace = case.mounted(case.ops, "implementation", chosen)["workspace"]
        self.assertEqual(Path(workspace, "harness.py").read_text(), "print('partial work')\n")

    def test_a_legacy_deploy_carries_a_cancelled_never_prepared_round_and_the_first_start_settles_it(self):
        """0E5 DEPLOY RULE (b): a cancelled Run whose next round never prepared (its launch died before preparation:
        a claimed offer, a reserved allocation, a launch intent with no end) is carried and settled at first start;
        its cancellation's cleanup is then done and no dispatch effect is left."""
        from baton_v12.job_manager import admission_drain
        case, _attempt, retry = _held_retry(self, prepared_failed=False)
        self.assertEqual(_installed(case, "instance", "prepare-stop", "--request-id", "stop", "--reason", "deploy")[0], 0)
        work = self.guard(case)[0]["jobs"][0]["stages"][0]["work_id"]
        self.assertEqual(_installed(case, "job", "cancel", work, "--run", "job-a", "--reason", "deploy")[0], 0)
        found = self.deployed_from_legacy(case, retry)
        self.assertEqual(found["jobs"][0]["cancellation"]["cleanup"], {"state": "done"})
        self.assertEqual(admission_drain.pending_effects(case.job), [])

    def test_0EI_a_prepared_never_started_round_is_carried_and_the_first_start_settles_it(self):
        """Job 0EO (0EI slice 3, rule B): a prepared room moves with the store, so an attempt whose host preparation
        completed but which never started holds only records: the deploy carries it and the new runtime's first
        start settles it through the never-started settlement, its cleanup complete, its cancellation's cleanup done
        and no dispatch effect left. The WHOLE instance MOVED first, for real (`moved_instance`: every store and the
        workspace storage to new inodes in place, nothing patched), and the restarts replay. 0F6: the settlement removes
        the moved prepared room from the disk before it records the cleanup complete."""
        from baton_v12.job_manager import admission_drain, owner_settlement
        from baton_v12.worker_manager import attempts, workspaces
        from tests.manager.test_stopped_settlement import moved_instance
        case, _attempt, retry = _held_retry(self, prepared_failed=False, killed_after_preparation=True)
        self.assertIsNotNone(workspaces.preparation_completed(case.control, retry), "the retry did not prepare")
        self.assertEqual(_room(case, retry), ["inputs", "workspace"])
        self.assertIsNone(attempts.attempt_runtime_of(case.control, retry)["runtime_id"])
        self.assertTrue(owner_settlement.records_only(case.control, retry))
        case.job.close()
        case.control.close()
        moved = moved_instance(self, case.root)
        self.assertTrue({os.path.relpath(one, case.root) for one in (case.job_path, case.control_path, case.authority_path)} <= set(moved))
        case.job, case.control = case.stores("moved-instance")
        self.assertEqual(_installed(case, "instance", "prepare-stop", "--request-id", "stop", "--reason", "deploy")[0], 0)
        work = self.guard(case)[0]["jobs"][0]["stages"][0]["work_id"]
        self.assertEqual(_installed(case, "job", "cancel", work, "--run", "job-a", "--reason", "deploy")[0], 0)
        found = self.deployed_from_legacy(case, retry)
        self.assertEqual(attempts.attempt_runtime_of(case.control, retry)["cleanup"], "complete")
        self.assertEqual(_room(case, retry), [])
        self.assertEqual(found["jobs"][0]["cancellation"]["cleanup"], {"state": "done"})
        self.assertEqual(admission_drain.pending_effects(case.job), [])

    def test_0F6_settling_a_prepared_never_started_round_removes_its_room_then_records_its_cleanup(self):
        """Job 0F6 (owner 2026-12-27): a cancelled Run's prepared never-started round is settled by the owner's
        `run settle-attempt`: its prepared roots are off the disk, then its cleanup is recorded complete (the cleanup
        record names what was removed). The same settle again replays and still says complete."""
        from baton_v12.worker_manager import attempts, intake
        case, retry = self.cancelled_prepared_round()
        code, out = _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-1")
        self.assertEqual(code, 0, out)
        self.assertEqual(_room(case, retry), [])
        self.assertEqual(attempts.attempt_runtime_of(case.control, retry)["cleanup"], "complete")
        [record] = _cleanup_records(case, retry)
        self.assertEqual((record["kind"], json.loads(record["result"])["removed"]), (intake.UNSTARTED_CLEANUP_KIND, ["inputs", "workspace"]))
        code, out = _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-2")
        self.assertEqual(code, 0, out)
        self.assertEqual(attempts.attempt_runtime_of(case.control, retry)["cleanup"], "complete")
        self.assertEqual(len(_cleanup_records(case, retry)), 1)

    def test_0F6_a_room_that_cannot_be_removed_leaves_the_cleanup_owed_with_its_settle(self):
        """Job 0F6: the room's removal fails (SIMULATED: the filesystem refuses an unlink inside the prepared
        workspace), so cleanup is NOT recorded complete: it stays pending (owed), the room stays, and the refusal
        carries the complete settle that repeats it (its Run, phase and attempt). The failed walk ended its own removal
        ownership, so once the filesystem allows it that settle, run as printed, removes the room and records the
        cleanup complete."""
        import os as _os
        from baton_v12 import command_line
        from baton_v12.contracts import ContractRefusal
        from baton_v12.worker_manager import attempts, workspaces
        from tools import command_errors
        case, retry = self.cancelled_prepared_round()
        real_unlink = _os.unlink

        def refused(name, *arguments, **keywords):
            raise PermissionError(13, "Permission denied (SIMULATED)", name)
        with mock.patch("os.unlink", refused), self.assertRaises(ContractRefusal) as raised:
            _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-1")
        self.assertIs(_os.unlink, real_unlink)
        self.assertIn("its prepared room could not be removed (PermissionError", str(raised.exception))
        self.assertIn("its cleanup stays owed, not complete", str(raised.exception))
        self.assertEqual(attempts.attempt_runtime_of(case.control, retry)["cleanup"], "pending")
        self.assertEqual(_cleanup_records(case, retry), [])
        self.assertEqual(_room(case, retry), ["inputs", "workspace"])
        self.assertEqual(workspaces.standing_removal(case.control, retry), [], "the failed walk's ownership stayed open")
        printed = "\n".join(command_errors.exit_lines(raised.exception))
        self.assertNotIn("<", printed)
        code, out = _printed(case, printed, " run settle-attempt job-a --phase implementation --attempt " + retry,
                             executable=command_line.executable())
        self.assertEqual(code, 0, out)
        self.assertEqual(_room(case, retry), [])
        self.assertEqual(attempts.attempt_runtime_of(case.control, retry)["cleanup"], "complete")
        self.assertEqual(len(_cleanup_records(case, retry)), 1)

    def test_0F6_an_unreadable_storage_claim_leaves_the_cleanup_owed(self):
        """Job 0F6: the workspace storage's authority marker cannot be read as this build's document (SIMULATED:
        garbage written over it), so where the room is cannot be established: the settle refuses, cleanup stays
        pending and the room stays -- never `complete` over a room it could not reach. With the marker restored the
        same settle removes the room and records the cleanup."""
        from baton_v12.contracts import ContractRefusal
        from baton_v12.worker_manager import attempts, workspaces
        case, retry = self.cancelled_prepared_round()
        marker = Path(workspaces._authority_marker(workspaces.configured_workspace_storage(case.control).place))
        kept = marker.read_bytes() if marker.exists() else None
        marker.write_bytes(b"not a marker")
        try:
            with self.assertRaises(ContractRefusal) as raised:
                _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-1")
        finally:
            marker.write_bytes(kept) if kept is not None else marker.unlink()
        self.assertIn("workspace authority marker", str(raised.exception))
        self.assertEqual(attempts.attempt_runtime_of(case.control, retry)["cleanup"], "pending")
        self.assertEqual(_room(case, retry), ["inputs", "workspace"])
        code, out = _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-2")
        self.assertEqual(code, 0, out)
        self.assertEqual(_room(case, retry), [])
        self.assertEqual(attempts.attempt_runtime_of(case.control, retry)["cleanup"], "complete")

    def test_0F6_a_complete_record_an_earlier_build_left_beside_its_room_has_the_room_removed_on_replay(self):
        """Job 0F6: an earlier build recorded the cleanup complete and left the room on disk (SIMULATED: the first
        settle runs with no removal, as that build did). The record stands; the settle's replay removes the room."""
        from baton_v12.worker_manager import attempts, intake
        case, retry = self.cancelled_prepared_round()
        with mock.patch.object(intake, "_removed_unstarted_room", return_value=()):
            code, out = _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-1")
        self.assertEqual(code, 0, out)
        self.assertEqual((attempts.attempt_runtime_of(case.control, retry)["cleanup"], _room(case, retry)), ("complete", ["inputs", "workspace"]))
        code, out = _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-2")
        self.assertEqual(code, 0, out)
        self.assertEqual((attempts.attempt_runtime_of(case.control, retry)["cleanup"], _room(case, retry)), ("complete", []))

    def test_0F6_an_unreadable_room_stays_owed_and_its_printed_settle_succeeds_once_repaired(self):
        """Job 0F6 (owner rule: removal is idempotent and always reconcilable): the prepared workspace cannot be read
        (mode 000, for real: the remover's typed refusal, not a raw OSError), so cleanup stays pending (owed) with the
        complete settle; nothing is left that refuses it. Permissions repaired, that settle run as printed removes the
        room and records the cleanup; the same settle again is a replay that changes nothing."""
        from baton_v12 import command_line
        from baton_v12.contracts import ContractRefusal
        from baton_v12.worker_manager import attempts, workspaces
        from tools import command_errors
        case, retry = self.cancelled_prepared_round()
        root = os.path.join(workspaces.configured_workspace_storage(case.control).place, retry, "workspace")
        os.chmod(root, 0o000)
        try:
            with self.assertRaises(ContractRefusal) as raised:
                _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-1")
        finally:
            os.chmod(root, 0o700)
        self.assertIn("its prepared room could not be removed (ContractRefusal", str(raised.exception))
        self.assertEqual((attempts.attempt_runtime_of(case.control, retry)["cleanup"], _room(case, retry)), ("pending", ["inputs", "workspace"]))
        self.assertEqual(workspaces.standing_removal(case.control, retry), [])
        printed = "\n".join(command_errors.exit_lines(raised.exception))
        code, out = _printed(case, printed, " run settle-attempt job-a --phase implementation --attempt " + retry,
                             executable=command_line.executable())
        self.assertEqual(code, 0, out)
        self.assertEqual((attempts.attempt_runtime_of(case.control, retry)["cleanup"], _room(case, retry)), ("complete", []))
        code, out = _printed(case, printed, " run settle-attempt job-a --phase implementation --attempt " + retry,
                             executable=command_line.executable())
        self.assertEqual(code, 0, out)
        self.assertEqual(len(_cleanup_records(case, retry)), 1)

    def test_0F6_a_crash_after_the_last_rmdir_before_its_completion_is_reconciled(self):
        """Job 0F6: the manager dies after the room's last `rmdir` and before the removal's completion record
        (SIMULATED: the completion raises KeyboardInterrupt once), leaving the removal ownership standing and cleanup
        pending (owed). The next settle closes that interrupted ownership, finds the room absent, and records the
        cleanup complete; a further settle is a replay that changes nothing."""
        from baton_v12.worker_manager import attempts, workspaces
        case, retry = self.cancelled_prepared_round()
        real = workspaces._completed_removal
        died = []

        def crash(control, assignment_id, owned, value, what, failed=None):
            if value and not died:
                died.append(owned["ordinal"])
                raise KeyboardInterrupt("SIMULATED: the manager dies after removing the room of " + assignment_id)
            return real(control, assignment_id, owned, value, what, failed=failed)
        with mock.patch.object(workspaces, "_completed_removal", crash), self.assertRaises(KeyboardInterrupt):
            _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-1")
        self.assertEqual((attempts.attempt_runtime_of(case.control, retry)["cleanup"], _room(case, retry)), ("pending", []))
        self.assertEqual([ordinal for ordinal, _ in workspaces.standing_removal(case.control, retry)], died)
        code, out = _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-2")
        self.assertEqual(code, 0, out)
        self.assertEqual(attempts.attempt_runtime_of(case.control, retry)["cleanup"], "complete")
        self.assertEqual(workspaces.standing_removal(case.control, retry), [])
        self.assertEqual(json.loads(_cleanup_records(case, retry)[0]["result"])["removed"], [])
        code, out = _installed(case, "run", "settle-attempt", "job-a", "--phase", "implementation", "--attempt", retry, "--request-id", "settle-3")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(_cleanup_records(case, retry)), 1)

    def cancelled_prepared_round(self):
        """(case, retry): `_held_retry` with its retry prepared and never started (its room on disk), its Run
        cancelled by `job cancel --run`."""
        case, _attempt, retry = _held_retry(self, prepared_failed=False, killed_after_preparation=True)
        self.assertEqual(_room(case, retry), ["inputs", "workspace"])
        work = self.guard(case)[0]["jobs"][0]["stages"][0]["work_id"]
        self.assertEqual(_installed(case, "job", "cancel", work, "--run", "job-a", "--reason", "deploy")[0], 0)
        return case, retry

    def classified(self, case, retry):
        """0EC (Drift 0E4: views never hide information): the held RETRY as the status read's drain safety publishes
        it (`admission_control.safety.attempts`, the deploy's reading, with its `facts`) and as `job status J`
        (`job_status.run_words`), the viewer's and the TUI's Details (`job_view` facts, `owner_facts`) print it,
        whatever the Run's headline; its facts are `owner_settlement.held_facts`, read from the control store
        (`records_only`: THE deploy classifier). Answers its published facts."""
        from baton_v12.job_manager import owner_settlement
        from baton_v12.worker_manager import ControlStore
        from tests.tools import held_attempt_views
        found = self.guard(case)[0]
        facts = held_attempt_views.shown(self, found, found["jobs"][0]["job_id"], retry)
        with ControlStore.open_readonly(case.control_path, incarnation="0EC-reader", clock=lambda: fixtures.NOW) as control:
            self.assertEqual(facts, owner_settlement.held_facts(control, retry))
        return facts

    def test_0EC_every_held_retry_is_classified_open_or_cancelled(self):
        """0EC: a retry failed in preparation on an OPEN Run (a runtime record), one whose launch died
        before any preparation (no runtime record, a reserved allocation), and a prepared never-started one whose Run
        was cancelled with no manager serving since (cleanup pending) are each classified on every view."""
        case, _attempt, retry = _held_retry(self, prepared_failed=True)
        held = self.classified(case, retry)
        # A failed preparation started nothing: records only (0E5 DEPLOY RULE (a)), though it has a runtime record.
        self.assertEqual((held["runtime_record"], held["preparation_recorded"], held["records_only"]), (True, False, True), held)
        case, _attempt, retry = _held_retry(self, prepared_failed=False)
        held = self.classified(case, retry)
        self.assertEqual((held["runtime_record"], held["runtime_id"], held["preparation_recorded"]), (False, None, False), held)
        case, retry = self.cancelled_prepared_round()
        held = self.classified(case, retry)
        self.assertEqual((held["preparation_recorded"], held["records_only"]), (True, True), held)

    def test_a_retry_failed_in_preparation_is_named_by_the_deploy_and_settled_under_an_open_stop(self):
        """Job 0E5 (a), (d): under an open prepare-stop the held retry that failed in preparation holds an offer, an
        unsettled runtime and resource use. The deploy refusal names every blocker drain-status lists, with the
        retry's settle-attempt; status offers the same settle; settle-attempt settles it (never "requires recorded
        completed host preparation"), drain-status is then clear, the guard accepts, and after the resume the owner's
        Start keeps the killed writer's earlier edit."""
        from baton_v12.job_manager import episodes
        from tools import job_observation
        case, attempt, retry = _held_retry(self, prepared_failed=True)
        self.assertEqual(_installed(case, "instance", "prepare-stop", "--request-id", "stop", "--reason", "deploy")[0], 0)
        found, unresolved, said, order = self.guard(case)
        blockers = found["admission_control"]["safety"]["blockers"]
        self.assertEqual(sorted(one.split(":")[0] for one in blockers),
                         ["live or uncertain runtime", "outstanding offer", "unsettled resource use"], blockers)
        self.assertEqual([one["attempt_id"] for one in found["admission_control"]["safety"]["attempts"]], [retry])
        self.assertTrue(unresolved)
        for blocker in blockers:
            self.assertIn(blocker, said)
        [settle] = [one for one in order if one["label"].startswith("2. Settle ")]
        self.assertTrue(settle["label"].endswith(" attempt " + retry), settle)
        self.assertEqual(settle["command"][settle["command"].index("--attempt") + 1], retry)
        job = found["jobs"][0]
        actions = job_observation.decision_actions(job, job_observation.job_view(found, job)["phases"])
        self.assertIn("--attempt " + retry, actions[0]["command"])
        # Review r2 C-d: the deploy reads the INSTALLED_LEGACY runtime's status; it names the same blockers and exit.
        older, older_unresolved, older_said, older_order = self.guard(case, installed=INSTALLED_LEGACY)
        self.assertNotIn("attempts", older["admission_control"]["safety"])
        self.assertTrue(older_unresolved)
        for blocker in blockers:
            self.assertIn(blocker, older_said)
        [older_settle] = [one for one in older_order if one["label"].startswith("2. Settle ")]
        self.assertEqual(older_settle["command"], settle["command"])
        # The owner follows the printed exit, its placeholder filled, under the open stop.
        from tools import command_errors
        from baton_v12 import exits
        printed = "\n".join(command_errors.exit_lines(exits.attach(RuntimeError(), [older_settle])))
        code, out = _printed(case, printed, " run settle-attempt ", retry)
        self.assertEqual(code, 0, out)
        found, unresolved, _said, _order = self.guard(case)
        self.assertEqual((found["admission_control"]["safety"]["blockers"], unresolved), ([], []))
        self.assertEqual(_installed(case, "instance", "resume-execution", "--request-id", "resume", "--epoch", "1")[0], 0)
        chosen = case.select("implementation", "after-the-move", "Continue after the deploy.")["attempt_id"]
        self.assertNotIn(chosen, (attempt, retry))
        case.reconnect()
        case.drive(case.job, case.ops, "implementation", "waiting")
        self.assertEqual(episodes.live_of(case.job, case.JOB_ID + "/implementation")["attempt_id"], chosen)
        workspace = case.mounted(case.ops, "implementation", chosen)["workspace"]
        self.assertEqual(Path(workspace, "harness.py").read_text(), "print('partial work')\n")

    def test_a_never_prepared_retry_settles_open_or_cancelled_and_its_launch_intent_ends(self):
        """Job 0E5 (b), (c): a retry whose launch died before any preparation (no runtime record, a claimed offer, a
        reserved allocation and a launch intent with no end). Under an open stop the deploy refusal names it with its
        settle-attempt; that settle (a cancelled Run's too, after `job cancel --run`) succeeds instead of refusing
        "stopped settlement requires recorded completed host preparation"; the cancellation's cleanup is then done,
        drain-status is clear, the guard accepts and execution resumes."""
        case, _attempt, retry = _held_retry(self, prepared_failed=False)
        from baton_v12.job_manager import admission_drain
        self.assertEqual([one["action"] for one in admission_drain.pending_effects(case.job)], ["launch"])
        self.assertEqual(_installed(case, "instance", "prepare-stop", "--request-id", "stop", "--reason", "deploy")[0], 0)
        found, unresolved, said, order = self.guard(case)
        self.assertEqual(sorted(one.split(":")[0] for one in found["admission_control"]["safety"]["blockers"]),
                         ["outstanding offer", "unsettled allocation", "unsettled dispatch"])
        self.assertTrue(unresolved)
        self.assertTrue(any(one["command"] and retry in one["command"] and "settle-attempt" in one["command"] for one in order), order)
        work = found["jobs"][0]["stages"][0]["work_id"]
        self.assertEqual(_installed(case, "job", "cancel", work, "--run", "job-a", "--reason", "deploy")[0], 0)
        # Review r2 C-c: the owner runs the settle the deploy refusal printed -- a cancelled Run's too -- never a
        # hand-built one.
        _found, _unresolved, _said, order = self.guard(case)
        from tools import command_errors
        from baton_v12 import exits
        printed = "\n".join(command_errors.exit_lines(exits.attach(RuntimeError(), order)))
        code, out = _printed(case, printed, " run settle-attempt ", retry)
        self.assertEqual(code, 0, out)
        self.assertNotIn("requires recorded completed host preparation", out)
        found, unresolved, _said, _order = self.guard(case)
        self.assertEqual((found["admission_control"]["safety"]["blockers"], unresolved), ([], []))
        self.assertEqual(found["jobs"][0]["cancellation"]["cleanup"], {"state": "done"})
        self.assertEqual(admission_drain.pending_effects(case.job), [])
        self.assertEqual(_installed(case, "instance", "resume-execution", "--request-id", "resume", "--epoch", "1")[0], 0)

    def test_a_run_failed_by_the_negative_exit_recovers_with_the_offered_start(self):
        """Job 0DG recovery: a Run that already FAILED this way (attempt 2's preparation refused on the -9;
        SIMULATED by reading the session ledger as an earlier release did, without the shared form) offers the
        owner Start in its DECISION; on this release that same exit starts attempt 3."""
        from baton_v12.job_manager import episodes, status
        from baton_v12.worker_manager import session_continuity
        from tools import job_observation

        class Raw:
            @staticmethod
            def exit_status(value):
                return value if type(value) is int else None
        # An earlier release's worker wrote Python's -9 into its session ledger, and its manager settled it as written.
        with mock.patch("claude_agent._exit_status", Raw.exit_status), mock.patch.object(session_continuity, "exit_status", Raw.exit_status):
            case, attempt = _signal_ended_claude(self, returncode=-9)
            for _ in range(3):
                sweep(case.job, case.ops, now=fixtures.NOW)
            failed = case.select("implementation", "after-sigkill", "Continue after the provider was killed.")["attempt_id"]
            case.reconnect()
            for _ in range(3):
                sweep(case.job, case.ops, now=fixtures.NOW)
        document = status(case.job, case.ops, observed_at=fixtures.NOW)
        job = document["jobs"][0]
        self.assertEqual(job["stages"][0]["state"], "exceptional")
        view = job_observation.job_view(document, job)
        # 0E5: first the never-started retry's settle-attempt (it works under an open stop), then the DECISION.
        settle, action = job_observation.decision_actions(job, view["phases"])
        self.assertEqual(settle["command"].split()[1:3], ["run", "settle-attempt"], settle)
        self.assertIn("--attempt " + failed, settle["command"])
        self.assertIn(job_observation.SETTLE_UNSTARTED, settle["reason"])
        self.assertIn("NON-NEGATIVE", action["reason"])
        # Two alternatives in one DECISION, each its own command: retry with the owner Start, or cancel the Run.
        retry, cancel = action["command"].split("; ")
        self.assertTrue(retry.startswith("run start-phase job-a --instance <instance> --phase implementation --request-id "), retry)
        self.assertTrue(cancel.startswith("job cancel "), cancel)
        chosen = case.select("implementation", "recover", "Retry after the upgrade.")["attempt_id"]
        self.assertNotIn(chosen, (attempt, failed))
        case.reconnect()
        case.drive(case.job, case.ops, "implementation", "waiting")
        self.assertEqual(episodes.live_of(case.job, case.JOB_ID + "/implementation")["attempt_id"], chosen)
        # The killed writer's partial edit is in attempt 3's workspace: the owner Start keeps the interrupted line's head.
        workspace = case.mounted(case.ops, "implementation", chosen)["workspace"]
        self.assertEqual(Path(workspace, "harness.py").read_text(), "print('partial work')\n")

    def test_a_cancel_ends_an_unable_ending_that_froze_nothing(self):
        """(1) The field shape (Drift Job 003): the worker answered unable, its
        runtime was gone before the ending froze anything (simulated at the
        engine), and the owner's `job cancel` then retired it -- after which every
        tick refused "has no retained frozen result" for hours. Before the cancel
        the refusal names its exits and spends no preparation per tick; after it
        the ending is answered held once and is no longer owed."""
        from baton_v12.job_manager import cancellation, ending
        from baton_v12.worker_manager import attempts, frozen_output_of
        case, attempt = _signal_ended_claude(self)
        case.engine.__dict__.setdefault("gone", set()).add(attempts.attempt_runtime_of(case.control, attempt)["runtime_id"])
        counts = []
        for _ in range(3):
            said = self.conclude_reason(sweep(case.job, case.ops, now=fixtures.NOW))
            self.assertEqual(len(said), 1, said)
            for exit_ in ("still holds writer", "run settle-attempt", "job cancel", "job replace-run"):
                self.assertIn(exit_, said[0])
            counts.append(_admitted(case.control, attempt))
        self.assertLessEqual(counts[0], 2)
        self.assertEqual(set(counts), {counts[0]})
        cancellation.request(case.job, job_id=case.submission["jobs"][0]["job_id"], reason="D44")
        spoken = []
        for _ in range(6):
            spoken.append(self.conclude_reason(sweep(case.job, case.ops, now=fixtures.NOW)))
        held = [one for one in spoken if one and "froze anything" in one[0]]
        self.assertEqual(len(held), 1, spoken)
        self.assertEqual(spoken[-2:], [[], []], spoken)
        self.assertNotIn("no retained frozen result", str(spoken))
        self.assertEqual(ending.pending_endings(case.job), [])
        self.assertEqual(_admitted(case.control, attempt), counts[0])
        self.assertIsNone(frozen_output_of(case.control, attempt))
        place = held[0][0].split("files are kept at ", 1)[1]
        self.assertEqual(Path(place, "harness.py").read_text(), "print('partial work')\n")
