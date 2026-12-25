"""0AX: `status --until-change [--timeout S]`, the supported wait for change (`tools.status_wait`).

Every expected status word is taken from the TUI's own row model (`job_tui.view_of`, `job_tui._row_status`) for the
same document, never from a copied literal: the wait adds no words of its own. The source is fed documents in turn;
the clock and the sleep are the test's, so nothing waits in real time."""
import argparse
import copy
import io
import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from tools import job_tui, job_viewer, stack, status_wait
from tests.tools import test_job_tui as tui_tests
from baton_v12.job_manager import work_views


def works_doc(*, new=0, run_state="queued", parked_reason=None, phase="active", route="impl", extra=(), drop_quiet=False):
    """A Run-backed Job 0RR, a parked Job 0QQ and a Job 0AA holding mail, as the shared read publishes them."""
    run = tui_tests.queued_job("run-r") if run_state == "queued" else tui_tests.running_job("run-r")
    run["stages"][0]["work_id"] = "work-r"
    running = dict(tui_tests.progress_work("work-r", name="Running"), phase=phase, route=route, job_id="run-r", display_id="0RR")
    asked = dict(tui_tests.progress_work("work-a", name="Asked"), display_id="0AA", mail=dict(total=3, new=new, waiting=0))
    quiet = dict(tui_tests.progress_work("work-q", name="Quiet"), display_id="0QQ")
    if parked_reason:
        quiet["dependency_view"] = dict(ready=False, reason=parked_reason)
    works = [running, asked] + ([] if drop_quiet else [quiet]) + list(extra)
    doc = tui_tests.with_works(tui_tests.document(run), *works)
    return dict(doc, mail=work_views.mail_member(doc))


class Fed:
    """Documents in turn, as serialized bytes (the published form); an exception is raised."""

    def __init__(self, *readings):
        self.readings = list(readings)

    def __call__(self):
        taken = self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]
        if isinstance(taken, BaseException):
            raise taken
        return json.dumps(taken).encode()


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def waited(*readings, timeout=None, as_json=False, source=None, clock=None, **options):
    clock, out = clock or Clock(), io.StringIO()
    code = status_wait.wait(source or Fed(*readings), timeout=timeout, as_json=as_json, stream=out, clock=clock, sleep=clock.sleep, **options)
    return code, out.getvalue(), clock.now


def word(doc, identity):
    """The TUI row's status word of the Job `identity` in `doc`, from the model."""
    snapshot = job_viewer.read_snapshot(copy.deepcopy(doc), received_at=0.0)
    view = job_tui.view_of(snapshot)
    one = next(one for one in view.jobs if job_tui.job_identity(one) == identity)
    return job_tui._row_status(one[2], one[1], spelled=False)[0]


class UntilChange(unittest.TestCase):
    def test_a_status_word_change_is_one_line_in_the_models_words_and_exit_0(self):
        before, after = works_doc(), works_doc(run_state="running")
        self.assertNotEqual(word(before, "work-r"), word(after, "work-r"))
        code, out, _ = waited(before, before, after)
        self.assertEqual(code, status_wait.CHANGED)
        self.assertEqual(out, "0RR: %s -> %s\n" % (word(before, "work-r"), word(after, "work-r")))
        self.assertIn("IN PROGRESS", out, "the model's word, not the TUI's PROGRESS spelling")

    def test_mail_for_us_rising_names_the_job_and_the_instance(self):
        code, out, _ = waited(works_doc(), works_doc(new=1))
        self.assertEqual(code, status_wait.CHANGED)
        self.assertEqual(out.splitlines(), ["for us 0 -> 1", "0AA: mail new 0 -> 1"])

    def test_mail_falling_is_no_change_but_moves_the_baseline(self):
        code, out, _ = waited(works_doc(new=2), works_doc(new=0), works_doc(new=1))
        self.assertEqual(code, status_wait.CHANGED)
        self.assertEqual(out.splitlines(), ["for us 0 -> 1", "0AA: mail new 0 -> 1"])

    def test_a_job_appearing_and_disappearing(self):
        extra = dict(tui_tests.progress_work("work-n", name="New"), display_id="0NN")
        code, out, _ = waited(works_doc(), works_doc(extra=[extra], drop_quiet=True))
        self.assertEqual(code, status_wait.CHANGED)
        self.assertEqual(out.splitlines(), ["0NN: appeared (PARKED)", "0QQ: no longer listed (was PARKED)"])

    def test_phase_and_route_changes(self):
        code, out, _ = waited(works_doc(), works_doc(phase="block", route="review"))
        self.assertEqual(code, status_wait.CHANGED)
        self.assertIn("0RR: phase active -> block", out.splitlines())
        self.assertIn("0RR: route impl -> review", out.splitlines())

    def test_a_parked_jobs_detail_only_change_is_ignored_until_the_timeout(self):
        code, out, elapsed = waited(works_doc(), works_doc(parked_reason="waiting on 0AB"), timeout=7)
        self.assertEqual(code, status_wait.TIMEOUT)
        self.assertEqual(out, "no change in 7 s\n")
        self.assertAlmostEqual(elapsed, 7)

    def test_json_prints_the_changes_and_the_timeout(self):
        code, out, _ = waited(works_doc(), works_doc(new=1), as_json=True)
        self.assertEqual(code, status_wait.CHANGED)
        self.assertEqual(json.loads(out)["changes"], [
            dict(job=None, what="for_us", before=0, after=1), dict(job="0AA", what="mail_new", before=0, after=1)])
        code, out, _ = waited(works_doc(), timeout=3, as_json=True)
        self.assertEqual((code, json.loads(out)), (status_wait.TIMEOUT, {"changes": [], "timeout_seconds": 3}))

    def test_a_new_job_holding_new_mail_says_both(self):
        """Review r1 5: a new conversation Job with new mail, the instance's count unchanged, says both changes."""
        extra = dict(tui_tests.progress_work("work-n", name="Mail"), display_id="0NN", mail=dict(total=1, new=1, waiting=0))
        before = works_doc(new=1)
        after = works_doc(new=0, extra=[extra])
        self.assertEqual(before["mail"]["for_us"], after["mail"]["for_us"])
        code, out, _ = waited(before, after)
        self.assertEqual(code, status_wait.CHANGED)
        self.assertEqual(out.splitlines(), ["0NN: appeared (PARKED)", "0NN: mail new 0 -> 1"])

    def test_a_reading_finished_after_the_deadline_is_a_timeout(self):
        """Review r1 K: a slow read that ends after the deadline is not looked at; the wait times out (exit 3)."""
        clock = Clock()
        fed = Fed(works_doc(), works_doc(), works_doc(new=1))   # reads start at 0, 2 and 2.8 (the last before the 3 s deadline)

        def slow():
            taken = fed()
            if clock.now > 0:
                clock.now += 0.3      # each read takes 0.3 s: the last ends at 3.1, past the deadline
            return taken
        code, out, elapsed = waited(source=slow, clock=clock, timeout=3)
        self.assertEqual((code, out), (status_wait.TIMEOUT, "no change in 3 s\n"))
        self.assertGreater(elapsed, 3)

    def test_a_wait_shorter_than_one_poll_still_looks_before_it_expires(self):
        """Review r2 K: a 250 ms wait sees mail that arrived at 50 ms (its last reading starts before the deadline)."""
        clock = Clock()
        source = lambda: json.dumps(works_doc(new=1 if clock.now >= 0.05 else 0)).encode()
        code, out, elapsed = waited(source=source, clock=clock, timeout=0.25)
        self.assertEqual((code, out.splitlines()), (status_wait.CHANGED, ["for us 0 -> 1", "0AA: mail new 0 -> 1"]))
        self.assertLess(elapsed, 0.25)

    def test_expiry_takes_precedence_over_a_late_failure(self):
        """Review r2 C-b: a read that fails after the deadline ends the wait as a timeout (3), never unreadable (2)."""
        clock = Clock()
        fed = Fed(works_doc(), works_doc(), OSError("store gone"))

        def slow():
            if clock.now > 0:
                clock.now += 0.3      # the third read starts at 2.8 and fails at 3.1
            return fed()
        code, out, _ = waited(source=slow, clock=clock, timeout=3)
        self.assertEqual((code, out), (status_wait.TIMEOUT, "no change in 3 s\n"))
        # The same failure in time is unreadable.
        with self.assertRaisesRegex(status_wait.Unreadable, "OSError"):
            waited(works_doc(), OSError("store gone"), timeout=3)

    def test_a_malformed_mail_member_is_unreadable(self):
        """Review r2 concern: instance mail that is not a document is unreadable (exit 2), never a crash."""
        with self.assertRaisesRegex(status_wait.Unreadable, "mail member is list"):
            waited(works_doc(), dict(works_doc(), mail=[1]))

    def test_jobs_not_read_are_unreadable_never_all_disappeared(self):
        """Review r1 P: `work_read.state=unavailable` is no empty catalog."""
        blind = dict(works_doc(), works=[], work_read=dict(works_doc()["work_read"], state="unavailable", reason="store locked"))
        with self.assertRaisesRegex(status_wait.Unreadable, "store locked"):
            waited(works_doc(), blind)

    def test_for_us_watches_only_the_jobs_with_new_mail(self):
        code, out, _ = waited(works_doc(new=1), works_doc(new=0, run_state="running"), for_us=True)
        self.assertEqual(code, status_wait.CHANGED)
        self.assertEqual(out.splitlines(), ["0AA: no longer listed (was PARKED)"])

    def test_timeout_seconds_are_finite_and_positive(self):
        self.assertEqual(status_wait.seconds("2.5"), 2.5)
        for bad in ("0", "-1", "inf", "nan", "soon"):
            with self.subTest(bad=bad), self.assertRaises(argparse.ArgumentTypeError):
                status_wait.seconds(bad)

    def test_an_unreadable_reading_raises_for_the_callers_exit_2(self):
        """Review r1 D: every read failure goes through the viewers' refresh, whatever it raises."""
        from baton_v12.contracts import ContractRefusal
        for bad in (OSError("no snapshot"), {"schema": "other"}, ContractRefusal("refused", "precondition", "no Job store")):
            with self.subTest(bad=bad), self.assertRaises(status_wait.Unreadable):
                waited(bad)
        with self.assertRaises(status_wait.Unreadable):
            waited(works_doc(), OSError("gone"))


class StatusCommand(unittest.TestCase):
    """The `status` verb: options, refusals with their exit, and the documented exit codes."""

    def run_status(self, root, *operands):
        out = io.StringIO()
        code = stack.main(["--root", str(root), "status", *operands], stream=out, environ={"PATH": os.environ.get("PATH", "")})
        return code, out.getvalue()

    def test_timeout_without_a_readable_snapshot_exits_2_naming_status(self):
        with tempfile.TemporaryDirectory() as root:
            code, out = self.run_status(root, "--until-change", "--timeout", "1")
        self.assertEqual(code, 2)
        self.assertIn("refused: the status snapshot is unreadable", out)
        self.assertIn("status", out.split("says why")[0])

    def test_the_wait_times_out_with_exit_3_over_the_published_file(self):
        with tempfile.TemporaryDirectory() as root:
            Path(stack.snapshot_path(root)).write_text(json.dumps(works_doc()))
            original = status_wait.POLL_SECONDS
            status_wait.POLL_SECONDS = 0.01
            try:
                code, out = self.run_status(root, "--until-change", "--timeout", "0.05")
            finally:
                status_wait.POLL_SECONDS = original
        self.assertEqual((code, out), (3, "no change in 0.05 s\n"))

    def test_timeout_alone_waits_and_snapshot_and_for_us_combine(self):
        """Review r1 concerns: no operand refusal to retry by hand -- `--timeout` implies the wait, and `--snapshot`
        and `--for-us` combine with it."""
        with tempfile.TemporaryDirectory() as root:
            Path(stack.snapshot_path(root)).write_text(json.dumps(works_doc()))
            original = status_wait.POLL_SECONDS
            status_wait.POLL_SECONDS = 0.01
            try:
                for operands in (["--timeout", "0.03"], ["--until-change", "--snapshot", "--for-us", "--timeout", "0.03"]):
                    with self.subTest(operands=operands):
                        self.assertEqual(self.run_status(root, *operands), (3, "no change in 0.03 s\n"))
            finally:
                status_wait.POLL_SECONDS = original

    def test_an_infinite_timeout_is_refused_by_the_parser(self):
        with tempfile.TemporaryDirectory() as root, self.assertRaises(SystemExit) as raised, \
                mock.patch("sys.stderr", io.StringIO()) as err:
            self.run_status(root, "--until-change", "--timeout", "inf")
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("omit --timeout to wait without limit", err.getvalue())


if __name__ == "__main__":
    unittest.main()
