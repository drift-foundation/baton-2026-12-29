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
import time
import unittest
from unittest import mock
from pathlib import Path

from tools import job_status, job_tui, job_viewer, stack, status_wait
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

    def test_a_stopped_manager_ends_the_wait_at_once_and_a_new_mail_alert_wakes_it(self):
        """0G9 (Drift 2026-12-27): while this instance's manager is not running nothing is received, so the baseline
        says so and the wait ends at once (exit 0), never waiting silently; a declared AWAY does not end it. A mail
        attention line that appears later (a reply-required message of ours not received) is a change."""
        from baton_v12 import mail
        stopped = works_doc()
        stopped["mail"] = dict(stopped["mail"], team="ours", waiting_intake=1,
                               away=dict(states=[mail.AWAY_STOPPED], why="this instance's manager is not running", exits=[]))
        code, out, elapsed = waited(stopped, timeout=60, for_us=True)
        self.assertEqual((code, elapsed), (status_wait.CHANGED, 0.0))
        self.assertEqual(out, "mail: this team is AWAY: this instance's manager is not running; 1 message waiting in its mailbox\n")
        code, out, _ = waited(stopped, as_json=True)
        self.assertEqual(json.loads(out)["changes"], [dict(job=None, what="mail", before=None, after=work_views.mail_alerts(stopped["mail"])[0])])
        declared = works_doc()
        declared["mail"] = dict(declared["mail"], away=dict(states=[mail.AWAY_DECLARED], why="declared away", exits=[]))
        self.assertEqual(waited(declared, timeout=5)[:2], (status_wait.TIMEOUT, "no change in 5 s\n"))
        late = dict(message_id="m-1", team="net-tls", subject="Q", sent_at="2026-12-27T19:54:00.000Z", away="its manager is down")
        later = works_doc()
        later["mail"] = dict(later["mail"], unreceived=[late])
        code, out, _ = waited(works_doc(), later)
        self.assertEqual((code, out), (status_wait.CHANGED, "mail: " + mail.unreceived_line(late) + "\n"))
        self.assertEqual(waited(later, later, timeout=5)[:2], (status_wait.TIMEOUT, "no change in 5 s\n"),
                         "a standing alert is no change")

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

    def test_a_poll_naming_the_publication_already_read_reads_nothing(self):
        """0C6: the source's change token (`mark`) unchanged, a poll neither reads nor compares; a new mark reads and
        tells the change; a source without a mark (a live read) reads every poll."""
        before, after = works_doc(), works_doc(run_state="running")
        source = Fed(before, after)
        reads = []
        counted = lambda: reads.append(1) or source()     # noqa: E731
        marks = iter([1, 1, 1, 1, 2])
        counted.mark = lambda: next(marks)
        code, out, now = waited(source=counted)
        self.assertEqual((code, len(reads), now), (status_wait.CHANGED, 2, 4 * status_wait.POLL_SECONDS))
        self.assertEqual(out, "0RR: %s -> %s\n" % (word(before, "work-r"), word(after, "work-r")))
        unmarked, reads[:] = Fed(before, before, before, after), []
        code, _, _ = waited(source=lambda: reads.append(1) or unmarked())
        self.assertEqual((code, len(reads)), (status_wait.CHANGED, 4))

    def test_an_unchanged_mark_still_ends_at_the_timeout(self):
        source = Fed(works_doc())
        source.mark = lambda: "same"
        self.assertEqual(waited(source=source, timeout=10)[:2], (status_wait.TIMEOUT, "no change in 10 s\n"))

    def test_the_snapshot_file_mark_moves_with_each_publication(self):
        """0C6: `--snapshot` waits over the file itself (`stack._snapshot_mark`, `durable.file_mark`): every
        `write_live` moves its mark."""
        from baton_v12.job_manager import job_archive
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(stack._snapshot_mark(root))
            job_archive.write_live(stack.snapshot_path(root), {"jobs": []})
            first = stack._snapshot_mark(root)
            job_archive.write_live(stack.snapshot_path(root), {"jobs": [], "observed_at": "later"})
            self.assertNotIn(stack._snapshot_mark(root), (None, first))

    def test_an_unreadable_reading_raises_for_the_callers_exit_2(self):
        """Review r1 D: every read failure goes through the viewers' refresh, whatever it raises."""
        from baton_v12.contracts import ContractRefusal
        for bad in (OSError("no snapshot"), {"schema": "other"}, ContractRefusal("refused", "precondition", "no Job store")):
            with self.subTest(bad=bad), self.assertRaises(status_wait.Unreadable):
                waited(bad)
        with self.assertRaises(status_wait.Unreadable):
            waited(works_doc(), OSError("gone"))


def publish(root, document, started):
    """A publication as the publisher lands it: the document and the instant its read started."""
    from baton_v12.job_manager import job_archive
    job_archive.write_live(stack.snapshot_path(root), dict(document, read_started_ns=started))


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

    def plain(self, root, *, may_run, fresh_seconds=10.0, publisher=None):
        """`status --json` with a live reader that counts; `publisher` (a thread target) answers requests."""
        import threading
        reads, out, err = [], io.StringIO(), io.StringIO()
        with mock.patch.object(stack, "publisher_may_run", return_value=may_run), mock.patch("sys.stderr", err):
            answering = threading.Thread(target=publisher) if publisher else None
            if answering:
                answering.start()
            stack.status(root, stream=out, environ={}, as_json=True, fresh_seconds=fresh_seconds,
                         reader=lambda: reads.append(1) or works_doc(run_state="running"))
            if answering:
                answering.join(10)
        return json.loads(out.getvalue()), len(reads), err.getvalue()

    def test_plain_status_prints_the_first_publication_whose_read_started_after_it(self):
        """0C6 (owner 2026-12-25): while a publisher runs, plain `status` leaves a request and prints the publication
        of the first read that started after it -- the older one, though readable, is never printed; no live read."""
        with tempfile.TemporaryDirectory() as root:
            publish(root, works_doc(), time.time_ns() - 10 ** 9)

            def publisher():
                while not os.path.isdir(stack.requests_path(root)) or not os.listdir(stack.requests_path(root)):
                    time.sleep(0.01)
                publish(root, works_doc(run_state="running"), time.time_ns())
            printed, reads, err = self.plain(root, may_run=True, publisher=publisher)
            self.assertEqual((word(printed, "work-r"), reads, err), (word(works_doc(run_state="running"), "work-r"), 0, ""))
            self.assertEqual(os.listdir(stack.requests_path(root)), [])

    def test_with_no_publisher_or_nothing_published_status_reads_the_stores_itself(self):
        for may_run, published in ((False, True), (True, False)):
            with self.subTest(publisher=may_run, published=published), tempfile.TemporaryDirectory() as root:
                if published:
                    publish(root, works_doc(), time.time_ns())
                printed, reads, err = self.plain(root, may_run=may_run)
                self.assertEqual((word(printed, "work-r"), reads, err), (word(works_doc(run_state="running"), "work-r"), 1, ""))
                self.assertFalse(stack.requests_path(root).exists(), "no request is left without a publisher to answer")

    def test_a_publisher_that_does_not_answer_in_time_is_said_and_the_stores_are_read(self):
        """0C6: never a silent stale answer, never a hang: one line (stderr beside --json, first in the text)."""
        with tempfile.TemporaryDirectory() as root:
            publish(root, works_doc(), time.time_ns() - 10 ** 9)
            printed, reads, err = self.plain(root, may_run=True, fresh_seconds=0.2)
            self.assertEqual((word(printed, "work-r"), reads), (word(works_doc(run_state="running"), "work-r"), 1))
            line = "status: the publisher did not publish a fresh read within 0.2 s; this is this command's own live read\n"
            self.assertEqual(err, line)
            self.assertEqual(os.listdir(stack.requests_path(root)), [])
            out = io.StringIO()
            with mock.patch.object(stack, "publisher_may_run", return_value=True):
                stack.status(root, stream=out, environ={}, fresh_seconds=0.1, reader=lambda: works_doc(run_state="running"))
            self.assertEqual(out.getvalue().splitlines()[0], line.strip().replace("0.2 s", "0.1 s"))

    def test_until_change_wakes_on_the_next_publication_and_reads_nothing_between(self):
        """0C6: a watcher reads each NEW publication only (the publisher is the one reader): the change a fresh read
        published -- ADMITTED -> IN PROGRESS from an exchange file, or a deadline judged -- wakes it."""
        import threading
        before, after = works_doc(), works_doc(run_state="running")
        reads = []
        real = status_wait._read
        with tempfile.TemporaryDirectory() as root, mock.patch.object(status_wait, "POLL_SECONDS", 0.01), \
                mock.patch.object(status_wait, "_read", lambda *a, **k: reads.append(1) or real(*a, **k)):
            publish(root, before, time.time_ns())
            later = threading.Timer(0.3, lambda: publish(root, after, time.time_ns()))
            later.start()
            code, out = self.run_status(root, "--until-change", "--timeout", "10")
            later.join()
        self.assertEqual((code, out), (0, "0RR: %s -> %s\n" % (word(before, "work-r"), word(after, "work-r"))))
        self.assertEqual(len(reads), 2, "the baseline and the one new publication, across ~30 polls")

    def test_without_a_publisher_a_quiet_watch_reads_the_stores_at_most_every_30_s(self):
        """0C6 r5: no publisher running, `--until-change` does its own live read -- the baseline -- and no other within
        `LIVE_WATCH_SECONDS`, however often it polls; plain `status` still reads at once (above)."""
        reads = []
        with tempfile.TemporaryDirectory() as root, mock.patch.object(stack, "publisher_may_run", return_value=False), \
                mock.patch.object(stack, "configured", lambda environ: {}), \
                mock.patch.object(job_status, "read", lambda settings: reads.append(1) or works_doc()):
            code = stack.main(["--root", root, "status", "--until-change", "--timeout", "6"], stream=io.StringIO(),
                              environ={"PATH": os.environ.get("PATH", ""), stack.REQUIRED[0]: "set"})
        self.assertEqual((code, len(reads)), (status_wait.TIMEOUT, 1))
        self.assertEqual(stack.LIVE_WATCH_SECONDS, 30.0)

    def test_one_rule_answers_a_fresh_read_request(self):
        """0C6 r5 (D): `stack.answered`, the one rule the publisher and the waiting `status` share."""
        self.assertTrue(stack.answered(None, None))
        self.assertTrue(stack.answered(10, 10))
        self.assertFalse(stack.answered(10, 9))
        self.assertFalse(stack.answered(10, None))

    def test_status_json_carries_the_watch_facts_of_the_document_it_prints(self):
        """0EY: `status --json` adds its `watch` member (`status_wait.published`), the words a watcher utility reads
        without deriving one; the rest of the document is unchanged."""
        with tempfile.TemporaryDirectory() as root:
            Path(stack.snapshot_path(root)).write_text(json.dumps(works_doc(new=1)))
            code, out = self.run_status(root, "--json")
        printed = json.loads(out)
        held = printed.pop("watch")
        self.assertEqual((code, held), (0, status_wait.published(printed)))
        self.assertEqual({row["name"]: row["status"] for row in held["rows"]}["0RR"], word(printed, "work-r"))
        self.assertEqual((held["for_us"], {row["name"]: row["mail_new"] for row in held["rows"]}["0AA"]), (1, 1))

    def test_an_infinite_timeout_is_refused_by_the_parser(self):
        with tempfile.TemporaryDirectory() as root, self.assertRaises(SystemExit) as raised, \
                mock.patch("sys.stderr", io.StringIO()) as err:
            self.run_status(root, "--until-change", "--timeout", "inf")
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("omit --timeout to wait without limit", err.getvalue())


if __name__ == "__main__":
    unittest.main()
