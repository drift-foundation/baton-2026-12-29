"""Job 0EZ: the content-refusal fallback UTILITY (`v12/utils/content_refusal_fallback.py`), run as a team runs it --
its own process, against a fake `baton-v12-stack` that answers `status --json` with a document the real status model
composed (`tools.job_observation.project_jobs`) and records every other command it is given. No Docker, no live
provider, no instance."""
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools import job_observation, stack

UTILITY = Path(__file__).resolve().parents[3] / "utils" / "content_refusal_fallback.py"
REFUSED = ("This content was flagged for possible cybersecurity risk. If this seems wrong, try rephrasing your request.")
RAW = ["attempt", "logs", "--logs", "/state/launch/w-1/logs", "--attempt", "attempt-a", "read", "--stream", "provider.stdout", "--text"]

# The fake stack: `status ... --json` prints the document the test wrote; any other command is recorded, and answers
# the exit status and text the test set for its verb (default 0 and its committed receipt, RECEIPTS' shape).
FAKE = '''import json, sys
state = json.load(open(%r))
argv = sys.argv[1:]
if argv[:1] == ["status"]:
    if state.get("status_fails"):
        sys.stderr.write("stack: no status document is available for export\\n")
        sys.exit(2)
    print(json.dumps(state["document"]))
    sys.exit(0)
with open(%r, "a") as log:
    log.write(json.dumps(argv) + "\\n")
code, text = state.get("answers", {}).get(argv[1] if len(argv) > 1 else "", [0, json.dumps(state["receipts"].get(argv[1], {}))])
(sys.stderr if code else sys.stdout).write(text + "\\n")
sys.exit(code)
'''


# The receipts the serving manager commits (`owner_settlement.settle`: the settled attempt and its operation;
# `owner_phase_start.admit`: the admission instant), and a pending answer's shape (`state: pending`).
RECEIPTS = {"settle-attempt": {"operation_id": "owner.settlement:1", "attempt_id": "attempt-a", "job_id": "run-a"},
            "start-phase": {"job_id": "run-a", "opened": {}, "admitted_at": "2026-11-19T18:01:00.000Z"}}
PENDING = {"state": "pending", "request_id": "r-1", "job_id": "run-a", "message": "Retry identical operands."}


# The scheduler's published required-diversity exclusions (`scheduler.diversity_exclusion`), exactly as
# `tests.tools.test_reviewer_identity` proves the status document carries them, in both directions of the binding.
DELIVERING = {"filter": "provider-diversity", "direction": "delivering", "workers": ["impl-claude", "review-opus"], "providers": ["claude"]}
REVIEW = {"filter": "provider-diversity", "direction": "review", "workers": ["impl-a", "review-fable", "review-opus"], "providers": ["claude"]}


def run_document(*, failure="content refusal", provider="codex", execution="quiescent", settled=False, phase="implementation",
                 exclusion=None):
    """A status document of one Run whose PHASE attempt the provider failed with FAILURE, as the status model projects
    it (its Job row's `next_actions`), the stage carrying the scheduler's published EXCLUSION when given."""
    runtime = {"execution_runtime": "destroyed" if settled else execution, "cleanup": "retained" if settled else "pending",
               "model_attribution_hold": "model-attribution-faulted", "provider_failure": failure,
               "provider_failure_detail": {"message": REFUSED if failure == "content refusal" else "stream disconnected",
                                           "provider": provider, "raw_error": RAW}}
    stage = {"stage_id": "stage-impl", "kind": "implementation", "state": "running", "attempt_id": "attempt-a",
             "episode": 1, "episodes": [{"episode": 1, "attempt_id": "attempt-a"}],
             "allocation": {"episode": 1, "assignment_id": "attempt-a", "worker_id": "w-1",
                            "allocation_state": "released" if settled else "reserved"},
             "runtime": runtime, "exchange": {"states": []}}
    stages = [stage]
    if phase == "review":
        stage.update(stage_id="stage-review", kind="review", stage_kind="review")
        stages.insert(0, {"stage_id": "stage-impl", "kind": "implementation", "stage_kind": "produce", "state": "completed",
                          "attempt_id": "attempt-i", "episode": 1, "episodes": [{"episode": 1, "attempt_id": "attempt-i"}],
                          "allocation": {"episode": 1, "assignment_id": "attempt-i", "worker_id": "w-0", "allocation_state": "released"},
                          "runtime": {"execution_runtime": "destroyed", "cleanup": "complete"}, "exchange": {"states": []}})
    if exclusion is not None:
        stage["provider_exclusion"] = exclusion
    document = {"schema": stack.STATUS_SCHEMA, "observed_at": "2026-11-19T18:00:00.000Z", "canonical": True,
                "incarnation": "publisher", "jobs": [{"job_id": "run-a", "submission_id": "submission-a", "stages": stages}],
                "job_rows": [{"work_id": "W1", "job_word": "ACTIVE", "acting_run": {"job_id": "run-a", "reference": "jobs"}}]}
    return job_observation.project_jobs(document)


class TheFallback(unittest.TestCase):

    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name)
        self.state, self.log, self.stack = self.root / "state.json", self.root / "calls.jsonl", self.root / "baton-v12-stack"
        self.stack.write_text("#!" + sys.executable + "\n" + FAKE % (str(self.state), str(self.log)))
        os.chmod(self.stack, 0o755)

    def utility(self, document, *extra, **state):
        self.state.write_text(json.dumps(dict(state, document=document, receipts=RECEIPTS)))
        done = subprocess.run([sys.executable, "-I", str(UTILITY), "--stack", str(self.stack), "--instance", "/i/instance.json",
                               "--provider", "claude", *extra], capture_output=True, text=True, timeout=120)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return done, calls

    def test_a_content_refusal_is_settled_and_its_phase_started_on_the_named_provider(self):
        document = run_document()
        # The exits it runs are the ones the status model offers for this hold, in its order.
        offered = [one["exit"]["label"] for one in document["job_rows"][0]["next_actions"] if one.get("act")]
        self.assertEqual(offered, ["Settle", "Start", "Reassign", "Cancel"])
        done, calls = self.utility(document)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual([call[:3] for call in calls], [["run", "settle-attempt", "run-a"], ["run", "start-phase", "run-a"]])
        settle, start = calls
        self.assertEqual(settle[3:9], ["--instance", "/i/instance.json", "--phase", "implementation", "--attempt", "attempt-a"])
        self.assertEqual(start[3:7] + start[-2:], ["--instance", "/i/instance.json", "--phase", "implementation", "--provider", "claude"])
        self.assertIn(REFUSED, done.stdout)
        self.assertIn("started implementation on claude", done.stdout)
        # Request ids are derived from the attempt: running it again replays the same two operations.
        ids = [call[call.index("--request-id") + 1] for call in calls]
        self.assertEqual(len(set(ids)), 2)
        self.log.unlink()
        _, again = self.utility(document)
        self.assertEqual([call[call.index("--request-id") + 1] for call in again], ids)

    def test_a_settled_refusal_is_only_started(self):
        done, calls = self.utility(run_document(settled=True))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual([call[:2] for call in calls], [["run", "start-phase"]])

    def test_any_other_provider_failure_prints_its_last_error_and_runs_nothing(self):
        done, calls = self.utility(run_document(failure="error"))
        self.assertEqual((done.returncode, calls), (1, []))
        self.assertIn("not a content refusal; left for a person", done.stdout)
        self.assertIn("provider failure: error (codex): stream disconnected", done.stdout)
        self.assertIn("raw error: " + str(self.stack) + " attempt logs --logs /state/launch/w-1/logs", done.stdout)

    def test_the_named_provider_having_refused_it_holds(self):
        """Near miss: the content was refused by the very provider the team names."""
        done, calls = self.utility(run_document(provider="claude"))
        self.assertEqual((done.returncode, calls), (1, []))
        self.assertIn("held: claude itself refused this content", done.stdout)

    def test_a_pending_settle_runs_no_start(self):
        """Review r1 3: a Settle the serving manager has not answered yet (exit 0, `state: pending`) is not a settlement."""
        done, calls = self.utility(run_document(), answers={"settle-attempt": [0, json.dumps(PENDING)]})
        self.assertEqual(done.returncode, 1)
        self.assertEqual([call[1] for call in calls], ["settle-attempt"])
        self.assertIn("pending: the serving manager has not answered this Settle yet", done.stdout)

    def test_a_pending_or_unrecognised_start_is_never_reported_started(self):
        """Review r1 4: only an admission receipt is a started phase."""
        for answer, said in ((json.dumps(PENDING), "pending: the serving manager has not answered this Start yet"),
                             ("{}", "held: Start answered no receipt this utility recognises: {}")):
            with self.subTest(answer=answer):
                done, calls = self.utility(run_document(), answers={"start-phase": [0, answer]})
                self.assertEqual(done.returncode, 1)
                self.assertEqual([call[1] for call in calls], ["settle-attempt", "start-phase"])
                self.assertIn(said, done.stdout)
                self.assertNotIn("started", done.stdout)
                self.log.unlink()
        # Near miss: a settlement receipt of another attempt is not this one's.
        done, calls = self.utility(run_document(), answers={"settle-attempt": [0, json.dumps(dict(RECEIPTS["settle-attempt"], attempt_id="attempt-b"))]})
        self.assertEqual(([call[1] for call in calls], done.returncode), (["settle-attempt"], 1))

    def test_a_provider_the_scheduler_excludes_holds_before_anything_runs(self):
        """Review r3 7/D (copilot class rule: never recompute a scheduler decision): the stage's published
        `provider_exclusion` alone decides -- a refused Codex implementation with a bound Claude reviewer (delivering)
        and its mirror, a refused Codex review of a Claude implementation (review). Nothing is settled or started."""
        for phase, exclusion in (("implementation", DELIVERING), ("review", REVIEW)):
            with self.subTest(phase=phase):
                self.log.unlink(missing_ok=True)
                done, calls = self.utility(run_document(phase=phase, exclusion=exclusion))
                self.assertEqual((done.returncode, calls), (1, []))
                self.assertIn("held: required provider diversity: the scheduler excludes every claude worker of this phase "
                              "(provider-diversity; %s: %s)" % (exclusion["direction"], ", ".join(exclusion["workers"])), done.stdout)
        # Near misses: an exclusion of another provider, or none, and the utility starts the phase on claude.
        for phase, exclusion in (("implementation", dict(DELIVERING, providers=["codex"], workers=["impl-codex"])),
                                 ("review", None)):
            with self.subTest(phase=phase, exclusion=exclusion):
                self.log.unlink(missing_ok=True)
                done, calls = self.utility(run_document(phase=phase, exclusion=exclusion))
                self.assertEqual(done.returncode, 0, done.stdout)
                self.assertEqual([call[1] for call in calls], ["settle-attempt", "start-phase"])
                self.assertEqual(calls[0][calls[0].index("--phase") + 1], phase)

    def test_a_start_baton_refuses_holds_and_says_so(self):
        """Any refusal Baton gives the Start leaves the phase held, printed whole."""
        refusal = "refused: selected provider has no eligible independent worker for this phase"
        done, calls = self.utility(run_document(), answers={"start-phase": [1, refusal]})
        self.assertEqual(done.returncode, 1)
        self.assertEqual([call[1] for call in calls], ["settle-attempt", "start-phase"])
        self.assertIn("held: Start refused (exit 1); Baton said:\n    " + refusal, done.stdout)
        self.assertNotIn("started", done.stdout)

    def test_a_refused_settle_runs_no_start(self):
        done, calls = self.utility(run_document(), answers={"settle-attempt": [1, "stack: refused"]})
        self.assertEqual(done.returncode, 1)
        self.assertEqual([call[1] for call in calls], ["settle-attempt"])

    def test_a_runtime_not_yet_stopped_is_left_alone(self):
        done, calls = self.utility(run_document(execution="running"))
        self.assertEqual((done.returncode, calls), (1, []))
        self.assertIn("held: status offers no Start on another provider yet", done.stdout)

    def test_dry_run_and_filters_run_nothing(self):
        done, calls = self.utility(run_document(), "--dry-run")
        self.assertEqual((done.returncode, calls), (0, []))
        self.assertEqual(done.stdout.count("would run: "), 2)
        done, calls = self.utility(run_document(), "--run", "run-b")
        self.assertEqual((done.returncode, calls, done.stdout), (0, [], ""))
        done, calls = self.utility(run_document(), "--phase", "review")
        self.assertEqual((done.returncode, calls, done.stdout), (0, [], ""))

    def test_nothing_held_is_nothing_to_do(self):
        document = run_document()
        document["job_rows"][0]["next_actions"] = []
        self.assertEqual(self.utility(document)[0].returncode, 0)

    def test_an_unreadable_status_is_exit_2(self):
        done, calls = self.utility(run_document(), status_fails=True)
        self.assertEqual((done.returncode, calls), (2, []))
        self.assertIn("no status document is available for export", done.stdout)

    def test_an_active_job_whose_acting_run_is_not_in_the_read_is_left_for_a_person(self):
        """Review r2 EDGE: a Job row whose Run this read does not hold (its word UNKNOWN) is never "nothing held"."""
        document = run_document()
        document["jobs"] = []
        document["job_rows"][0].update(next_actions=[], run_word="UNKNOWN", run_reason="the acting Run is not in this observation")
        done, calls = self.utility(document, "--phase", "review")
        self.assertEqual((done.returncode, calls), (1, []))
        self.assertIn("Run run-a: not in this read (the acting Run is not in this observation)", done.stdout)

    def test_a_status_without_its_job_projection_is_exit_2_never_nothing_held(self):
        """Review r1 EDGE: an unavailable Job projection carries no Job rows; that is not "nothing held"."""
        document = dict(run_document(), job_projection={"state": "unavailable", "reason": "authority store locked"}, job_rows=[])
        done, calls = self.utility(document)
        self.assertEqual((done.returncode, calls), (2, []))
        self.assertIn("no Job projection (authority store locked)", done.stdout)

    def test_the_utility_imports_nothing_of_baton(self):
        """Owner 2026-12-27: a utility uses only supported public commands and JSON."""
        tree = ast.parse(UTILITY.read_text())
        imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
        self.assertEqual(imported - set(sys.stdlib_module_names), set())


if __name__ == "__main__":
    unittest.main()
