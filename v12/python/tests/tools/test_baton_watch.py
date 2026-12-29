"""0EY (owner 2026-12-27): `utils/baton-watch`, the watcher UTILITY shipped beside the release.

It runs only the public `status --instance I --json` and reads its `watch` member. SIMULATION LABEL: the command
is simulated at that boundary -- in process by a `read` fed fixture status documents with the `watch` member the
real `status_wait.published` makes of them (the function `status --json` prints it with), parsed by the utility's
own `watched`, and once as a child
process running a fake `baton-v12-stack` executable that prints `status --json` documents in turn. The clock and
the sleep are the test's, so nothing waits in real time."""
import ast
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from tools import status_wait
from baton_v12.job_manager import work_views
from tests.tools import test_job_tui as tui_tests
from tests.tools.test_status_wait import Clock, works_doc, word

UTILITY = Path(__file__).resolve().parents[3] / "utils" / "baton-watch"


def _load():
    loader = importlib.machinery.SourceFileLoader("baton_watch_utility", str(UTILITY))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


watch = _load()


def facts(doc):
    """The `watch` member `status --json` prints for `doc` (`status_wait.published`, the one builder)."""
    return status_wait.published(json.loads(json.dumps(doc)))


def printed(doc):
    """`doc` as `status --json` prints it: with its `watch` member (kept when `doc` already carries one)."""
    return doc if "watch" in doc else dict(doc, watch=facts(doc))


def ran(*documents, argv=(), state=None):
    """(exit, printed, reads taken) of one watch over `documents` read in turn (the last repeats); a string is a
    failed read saying it."""
    readings, clock, out, taken = list(documents), Clock(), io.StringIO(), []

    def read(stack, instance):
        taken.append((stack, instance))
        one = readings.pop(0) if len(readings) > 1 else readings[0]
        return (None, one) if isinstance(one, str) else watch.watched(json.loads(json.dumps(printed(one))))
    options = ["--instance", "I.json", "--interval", "10", "--timeout", "100", *argv]
    if state is not None:
        options += ["--state", state]
    code = watch.main(options, read=read, clock=clock, sleep=clock.sleep, stream=out)
    return code, out.getvalue(), len(taken)


def with_0rr(**fields):
    """`works_doc()` as `status --json` prints it, Job 0RR's published row holding `fields` -- facts the fixtures
    cannot reach through the model (a BLOCKED or `Approved` word, a host progress cell)."""
    doc = works_doc()
    held = facts(doc)
    return dict(doc, watch=dict(held, rows=[dict(row, **fields) if row["name"] == "0RR" else row for row in held["rows"]]))


def said(*words, argv=()):
    """(exit, printed) of one watch over reads whose Job 0RR's status word is each of `words` in turn."""
    return ran(*[with_0rr(status=one) for one in words], argv=argv)[:2]


def failed(doc):
    """`doc` with Job 0RR's Run cancelled and settled -- a status word off the routine list."""
    held, run = copy.deepcopy(doc), tui_tests.settled_run("run-r")
    run["stages"][0]["work_id"] = "work-r"
    held["jobs"][0] = run
    return held


class StatusJsonCarriesTheWatchFacts(unittest.TestCase):
    def test_the_watch_member_is_the_waits_own_rows_in_the_models_words(self):
        doc = works_doc(new=1)
        held = facts(doc)
        rows = {row["name"]: row for row in held["rows"]}
        self.assertEqual(sorted(rows), ["0AA", "0QQ", "0RR"])
        self.assertEqual(rows["0RR"]["status"], word(doc, "work-r"))
        self.assertEqual((rows["0RR"]["id"], rows["0RR"]["phase"], rows["0RR"]["route"]), ("work-r", "active", "impl"))
        self.assertEqual((rows["0AA"]["mail_new"], rows["0AA"]["mail_total"], rows["0AA"]["owed"]), (1, 3, 0))
        self.assertEqual((held["for_us"], held["alerts"], held["receiving_stopped"]), (1, [], False))

    def test_jobs_not_read_are_unreadable_never_an_empty_list(self):
        doc = dict(works_doc(), work_read=dict(state="unavailable", reason="authority store locked"))
        self.assertIn("unreadable", facts(doc))
        self.assertNotIn("rows", facts(doc))


class WakesOnMailPresence(unittest.TestCase):
    def test_mail_already_present_at_the_first_read_wakes_naming_the_ack(self):
        """Drift 0FP: mail that landed between a wake and the re-arm is in the new watch's first read; it wakes."""
        code, out, reads = ran(works_doc(new=1))
        self.assertEqual((code, reads), (watch.WOKE, 1))
        self.assertEqual(out, "0AA: 1 new for us (to defer: --ack 0AA=3)\n")

    def test_an_owed_reply_is_named(self):
        doc = works_doc(new=1)
        doc["works"][1]["mail"] = dict(total=3, new=1, waiting=0, owed=[dict(message_id="m", team="drift", subject="S",
                                                                         created_at="t", number=2)])
        code, out, _ = ran(doc)
        self.assertEqual((code, out), (watch.WOKE, "0AA: 1 new for us, 1 reply owed (to defer: --ack 0AA=3)\n"))

    def test_a_deferred_job_wakes_again_when_another_message_lands(self):
        later = works_doc(new=2)
        later["works"][1]["mail"]["total"] = 4
        code, out, reads = ran(works_doc(new=1), works_doc(new=1), later, argv=["--ack", "0AA=3"])
        self.assertEqual((code, reads), (watch.WOKE, 3))
        self.assertEqual(out, "0AA: 2 new for us (to defer: --ack 0AA=4)\n")

    def test_an_ack_given_before_a_failed_first_read_still_defers(self):
        """Review r1 C-b: a failed read evaluates nothing, so the --ack waits for the next read."""
        self.assertEqual(ran("locked", works_doc(new=1), argv=["--ack", "0AA=3"])[0], watch.TIMEOUT)

    def test_an_ack_survives_failed_reads_across_a_re_arm(self):
        """Review r2 C-b: two failed reads exit 2; the unevaluated --ack is in the state for the re-armed watch."""
        with tempfile.TemporaryDirectory() as held:
            state = os.path.join(held, "watch.json")
            self.assertEqual(ran("locked", "locked", argv=["--ack", "0AA=3"], state=state)[0], watch.CANNOT_READ)
            self.assertEqual(ran(works_doc(new=1), state=state)[0], watch.TIMEOUT)

    def test_an_unwritable_state_prints_the_wake_and_exits_64(self):
        """Review r2 concern: the wake reason is never lost to a state that cannot be written."""
        with tempfile.TemporaryDirectory() as held:
            state = os.path.join(held, "missing-directory", "watch.json")
            with mock.patch("sys.stderr", io.StringIO()) as err:
                code, out, _ = ran(works_doc(new=1), state=state)
            self.assertEqual((code, out), (watch.USAGE, "0AA: 1 new for us (to defer: --ack 0AA=3)\n"))
            self.assertIn("choose a writable --state path", err.getvalue())

    def test_a_stale_ack_defers_nothing(self):
        self.assertEqual(ran(works_doc(new=1), argv=["--ack", "0AA=2"])[0], watch.WOKE)

    def test_no_mail_and_no_change_times_out_for_the_re_arm(self):
        code, out, reads = ran(works_doc())
        self.assertEqual((code, out, reads), (watch.TIMEOUT, "no wake in 100 s\n", 11))

    def test_the_state_keeps_an_ack_until_the_job_has_no_new_mail(self):
        with tempfile.TemporaryDirectory() as held:
            state = os.path.join(held, "watch.json")
            self.assertEqual(ran(works_doc(new=1), argv=["--ack", "0AA=3"], state=state)[0], watch.TIMEOUT)
            self.assertEqual(ran(works_doc(new=1), state=state)[0], watch.TIMEOUT, "the ack is kept by the state")
            self.assertEqual(ran(works_doc(new=0), state=state)[0], watch.TIMEOUT)
            self.assertEqual(ran(works_doc(new=1), state=state)[0], watch.WOKE, "read: the ack is gone")


class WakesOnJobChanges(unittest.TestCase):
    def test_a_non_routine_word_wakes_and_a_routine_one_does_not(self):
        before, after = works_doc(), failed(works_doc())
        code, out, reads = ran(before, before, after)
        self.assertEqual((code, reads), (watch.WOKE, 3))
        self.assertEqual(out, "0RR: %s -> %s\n" % (word(before, "work-r"), word(after, "work-r")))
        self.assertEqual(ran(before, works_doc(run_state="running"))[0], watch.TIMEOUT, "QUEUED -> IN PROGRESS is routine")

    def test_the_routine_list_is_overridable(self):
        before, after = works_doc(), failed(works_doc())
        self.assertEqual(ran(before, after, argv=["--routine", ",".join([*watch.ROUTINE, word(after, "work-r")])])[0],
                         watch.TIMEOUT)
        self.assertEqual(ran(before, works_doc(run_state="running"), argv=["--routine", "QUEUED"])[0], watch.WOKE)

    def test_a_non_parked_job_appearing_or_disappearing_wakes_and_a_parked_one_does_not(self):
        fresh = dict(tui_tests.progress_work("work-n", name="New"), display_id="0NN", phase="active", status="open")
        code, out, _ = ran(works_doc(), works_doc(extra=[fresh]))
        self.assertEqual((code, out), (watch.WOKE, "0NN: appeared (ACTIVE)\n"))
        code, out, _ = ran(works_doc(extra=[fresh]), works_doc())
        self.assertEqual((code, out), (watch.WOKE, "0NN: no longer listed (was ACTIVE)\n"))
        self.assertEqual(ran(works_doc(), works_doc(drop_quiet=True))[0], watch.TIMEOUT, "0QQ is parked")

    def test_parking_and_unparking_wake(self):
        parked = works_doc(phase="parked")
        self.assertEqual(ran(works_doc(), parked)[1].split(" (")[0], "0RR: parked")
        self.assertEqual(ran(parked, works_doc())[1].split(" (")[0], "0RR: unparked")

    def test_blocked_or_unknown_wakes_only_when_the_next_read_still_says_so(self):
        start = word(works_doc(), "work-r")
        for argv in ((), ("--job", "0RR")):
            with self.subTest(argv=argv):
                self.assertEqual(said(start, "BLOCKED", start, "UNKNOWN", start, argv=argv)[0], watch.TIMEOUT)
                self.assertEqual(said(start, "BLOCKED", "BLOCKED", argv=argv), (watch.WOKE, "0RR: %s -> BLOCKED\n" % start))
                self.assertEqual(said(start, "UNKNOWN", "UNKNOWN", argv=argv), (watch.WOKE, "0RR: %s -> UNKNOWN\n" % start))
                self.assertEqual(said(start, "FAILED", argv=argv), (watch.WOKE, "0RR: %s -> FAILED\n" % start), "no second read")

    def test_every_word_keeps_its_spelling_so_a_mixed_case_word_is_not_routine(self):
        """Review r1 #4: `Approved` or `CANCELLED -- cleanup needs attention` is a word off the routine list."""
        for one in ("Approved", "CANCELLED -- cleanup needs attention", "PARKED · Approved"):
            with self.subTest(word=one):
                self.assertEqual(said("QUEUED", one), (watch.WOKE, "0RR: QUEUED -> %s\n" % one))
        self.assertEqual(said("QUEUED", "PARKED · QUEUED")[0], watch.TIMEOUT, "every part routine")
        self.assertEqual(watch.parts("DONE · abc123 ARCHIVED"), ("DONE", "abc123"))

    def test_a_named_job_wakes_on_any_change_at_once(self):
        code, out, _ = ran(works_doc(), works_doc(route="review"), argv=["--job", "0RR"])
        self.assertEqual((code, out), (watch.WOKE, "0RR: route impl -> review\n"))
        code, out, _ = ran(works_doc(), works_doc(run_state="running"), argv=["--job", "work-r"])
        self.assertEqual((code, out.split(":")[0]), (watch.WOKE, "0RR"))
        self.assertEqual(ran(works_doc(), works_doc(route="review"))[0], watch.TIMEOUT, "unnamed: a route alone is routine")

    def test_a_named_job_wakes_when_its_current_run_moves_under_the_same_word(self):
        """Review r2 #7: finishing a host phase moves the progress cell `host/impl` -> `host` while the word stays
        HOST; a stage moving between states under one word is a change too. Both are the Run's stable facts."""
        self.assertEqual({row["name"]: row["stages"] for row in facts(works_doc())["rows"]}["0RR"], [["implementation", "queued"]])
        code, out, _ = ran(with_0rr(progress="host/impl"), with_0rr(progress="host"), argv=["--job", "0RR"])
        self.assertEqual((code, out), (watch.WOKE, "0RR: progress host/impl -> host\n"))
        self.assertEqual(ran(with_0rr(progress="host/impl"), with_0rr(progress="host"))[0], watch.TIMEOUT, "unnamed: routine")

    def test_a_stage_moving_starting_to_waiting_wakes_a_named_job_through_the_model(self):
        """Review r4 #7: `starting` and `waiting` show the same position and word (both `admitted`); the raw stage
        state still differs, so a named Job wakes."""
        def staged(state):
            doc = works_doc()
            doc["jobs"][0]["stages"][0]["state"] = state
            return doc
        before, after = staged("starting"), staged("waiting")
        self.assertEqual(word(before, "work-r"), word(after, "work-r"))
        code, out, _ = ran(before, after, argv=["--job", "0RR"])
        self.assertEqual((code, out), (watch.WOKE, "0RR: stages [['implementation', 'starting']] -> [['implementation', 'waiting']]\n"))

    def test_finishing_one_of_two_open_host_phases_wakes_a_named_job(self):
        """Review r3 #7: implementation and review host phases open; finishing implementation leaves the word HOST,
        the progress cell and the Run's stages unchanged; its host phase records move, so the watch wakes."""
        def hosted(finished):
            run = tui_tests.host_job("run-h", work_id="work-h")
            implementation = run["host"]["phases"][0]
            run["host"]["phases"].append(dict(implementation, phase="review"))
            run["host"]["current"] = "review"
            if finished:
                implementation.update(state="finished", finish=dict(outcome="success", recorded_at=tui_tests.NOW,
                                                                    actor="baton.slaw", evidence=["abc123"], note="done"))
            work = dict(tui_tests.progress_work("work-h", name="Hosted"), phase="active", job_id="run-h", display_id="0HH")
            return tui_tests.with_works(tui_tests.document(run), work)
        before, after = (dict(one, mail=work_views.mail_member(one)) for one in (hosted(False), hosted(True)))
        rows = [{row["name"]: row for row in facts(one)["rows"]}["0HH"] for one in (before, after)]
        self.assertEqual([(row["status"], row["progress"]) for row in rows][0], (rows[1]["status"], rows[1]["progress"]))
        code, out, _ = ran(before, after, argv=["--job", "0HH"])
        self.assertEqual(code, watch.WOKE)
        self.assertEqual(out, "0HH: host_phases [['implementation', 'open'], ['review', 'open']] -> "
                              "[['implementation', 'finished'], ['review', 'open']]\n")

    def test_a_named_job_wakes_on_a_change_of_its_published_record(self):
        """Review r1 #7: relabelling or revising a watched Job is a change of it."""
        relabelled = works_doc()
        relabelled["works"][0] = dict(relabelled["works"][0], labels=["urgent"], objective_revision=2)
        code, out, _ = ran(works_doc(), relabelled, argv=["--job", "0RR"])
        self.assertEqual((code, out), (watch.WOKE, "0RR: record labels, objective_revision changed\n"))
        self.assertEqual(ran(works_doc(), relabelled)[0], watch.TIMEOUT, "unnamed: a label is routine")

    def test_the_state_carries_the_baseline_across_a_re_arm(self):
        """A Job that failed while no watch ran still wakes the next one."""
        with tempfile.TemporaryDirectory() as held:
            state = os.path.join(held, "watch.json")
            self.assertEqual(ran(works_doc(), state=state)[0], watch.TIMEOUT)
            self.assertEqual(ran(failed(works_doc()), state=state)[0], watch.WOKE)
            self.assertEqual(ran(failed(works_doc()), state=state)[0], watch.TIMEOUT, "said once")
            self.assertEqual(ran(failed(works_doc()))[0], watch.TIMEOUT, "without a state the first read is the baseline")

    def test_reasons_share_one_line(self):
        code, out, _ = ran(works_doc(), failed(works_doc(new=1)))
        self.assertEqual(code, watch.WOKE)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertEqual(out.count("; "), 1)


class ReadsAndRefusals(unittest.TestCase):
    def test_one_unreadable_read_is_not_a_wake_two_are_exit_2_once(self):
        with tempfile.TemporaryDirectory() as held:
            state = os.path.join(held, "watch.json")
            code, out, reads = ran("locked", works_doc(), state=state)
            self.assertEqual((code, reads), (watch.TIMEOUT, 11))
            code, out, reads = ran("locked", "locked", state=state)
            self.assertEqual((code, out, reads), (watch.CANNOT_READ, "status could not be read twice: locked\n", 2))
            self.assertEqual(ran("locked", state=state)[:2], (watch.TIMEOUT, "no wake in 100 s; the status is still "
                                                                   "unreadable: locked\n"), "said once per episode")

    def test_a_damaged_state_file_names_its_removal(self):
        with tempfile.TemporaryDirectory() as held:
            state = Path(held) / "watch.json"
            state.write_text("{")
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                self.assertEqual(ran(works_doc(), state=str(state))[0], watch.USAGE)
            self.assertIn("rm -- " + str(state), err.getvalue())

    def test_a_json_file_that_is_not_a_watch_state_is_left_alone(self):
        """Review r1 concern: never advise removing an unrelated file chosen as --state."""
        with tempfile.TemporaryDirectory() as held:
            state = Path(held) / "it's mine.json"
            state.write_text('{"other": 1}')
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                self.assertEqual(ran(works_doc(), state=str(state))[0], watch.USAGE)
            self.assertEqual((state.read_text(), "rm" in err.getvalue()), ('{"other": 1}', False))
            self.assertIn("choose another --state path", err.getvalue())

    def test_a_malformed_ack_is_a_usage_error(self):
        for bad in ("0AA", "0AA=x", "=3"):
            with self.subTest(ack=bad), self.assertRaises(SystemExit) as exited, \
                    mock.patch("sys.stderr", io.StringIO()):
                ran(works_doc(), argv=["--ack", bad])
            self.assertEqual(exited.exception.code, watch.USAGE)


FAKE_STACK = '''#!/usr/bin/env python3
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "argv.jsonl"), "a") as out:
    out.write(json.dumps(sys.argv[1:]) + "\\n")
count = sum(1 for _ in open(os.path.join(here, "argv.jsonl")))
names = sorted(one for one in os.listdir(here) if one.startswith("doc-"))
sys.stdout.write(open(os.path.join(here, names[min(count, len(names)) - 1])).read())
'''


class TheShippedUtility(unittest.TestCase):
    def test_it_imports_nothing_of_baton(self):
        tree = ast.parse(UTILITY.read_text())
        imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        # The release ships it with the commit's mode, executable (`release.ship_utils`, 0I7; owner ruling 2026-12-28).
        self.assertEqual(imported - set(sys.stdlib_module_names), set())

    def test_the_command_runs_the_public_status_json_and_exits_for_the_re_arm(self):
        """The child process runs a fake `baton-v12-stack` printing status --json documents (the second holding new
        mail): the utility wakes at its second read with exit 0, having run exactly `status --instance I --json`."""
        with tempfile.TemporaryDirectory() as held:
            for number, doc in enumerate((works_doc(), works_doc(new=1)), 1):
                Path(held, "doc-%d.json" % number).write_text(json.dumps(dict(doc, watch=facts(doc))))
            stack = Path(held, "baton-v12-stack")
            stack.write_text(FAKE_STACK)
            stack.chmod(0o755)
            done = subprocess.run([sys.executable, "-I", str(UTILITY), "--instance", "/x/instance.json", "--stack", str(stack),
                                   "--interval", "0.01", "--timeout", "60"], capture_output=True, text=True, timeout=60)
            self.assertEqual((done.returncode, done.stdout), (watch.WOKE, "0AA: 1 new for us (to defer: --ack 0AA=3)\n"))
            calls = [json.loads(one) for one in Path(held, "argv.jsonl").read_text().splitlines()]
            self.assertEqual(calls, [["status", "--instance", "/x/instance.json", "--json"]] * 2)

    def test_a_status_without_the_watch_member_is_unreadable(self):
        with tempfile.TemporaryDirectory() as held:
            Path(held, "doc-1.json").write_text(json.dumps(works_doc()))
            stack = Path(held, "baton-v12-stack")
            stack.write_text(FAKE_STACK)
            stack.chmod(0o755)
            self.assertEqual(watch.read_status(str(stack), "I")[0], None)
            self.assertEqual(watch.watched(works_doc())[0], None)
            self.assertIn("no watch member", watch.read_status(str(stack), "I")[1])


if __name__ == "__main__":
    unittest.main()
