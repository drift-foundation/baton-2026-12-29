"""092 M6 (Job 0AA): cross-team mail between two instances, end to end (plan 6 M6; v12/docs/MAIL.md).

Each message here is composed and published by one instance's real `mail send` and recorded by the other's real
intake, so both instances' stores hold the exchange. HOME and XDG_CONFIG_HOME are the case's own directories, so the
shared registry and both mailboxes are too, as for two teams on one host.

REAL here:
  * `Exchange` and `Move`: two really installed fixture instances (`test_mail_send.MailCase`'s installer), each with
    its own Authority, Job and Control stores, its own `mail setup`, `mail send`, `mail receive` and `mail list`,
    and the real `instance export` / `instance import` of one at its own destination for the move;
  * `UrgentReplacement`: the sender is an installed instance as above. The receiver is the installed, serving
    instance of `test_parked_work_nomination.JoinedNomination`, with its own `mail setup` and `mail receive` and the
    installed `job cancel` and `job replace-run` commands;
  * `HeldAndMidTurn`: the sender is an installed instance as above. The receiver is the composed serving deployment
    of `test_native_handoffs.HandoffJobCase`, its real stores and the actual `claude_agent` workload. That
    deployment is no installed instance, so its intake is `mail_intake.receive` (the function `mail receive` runs
    for each message) over its own Authority, and its mailbox and registry entry are written as its `mail setup`
    writes them (`MailCase.other_team`).
SIMULATED: the providers are the fixtures' deterministic seams (scripted workers, or the composed deployment's
provider process seam). There is no live model, Docker or engine, and no live mail between real hosts.

DISPLAY (M4, Job 0AJ): at each step of `Exchange`, `Move` and `UrgentReplacement`, each installed instance's mail is
read as the owner sees it (`Display`): `status` and `status --json`, the publisher's `--serve-reads` document and the
TUI over that published file -- the instance `mail` member and each Job's `mail` member, the Jobs list MAIL column and
its steady state (0BL: standing mail blinks nothing), the header, the `f` filter and the Messages tab. Every surface reads the one published member, so each
side's counts agree with what the other side sent. `HeldAndMidTurn`'s receiver is no installed instance and has no
status or publisher of its own; its delivery tags are pinned by `test_mail_running_job`.

Transition receipts (plan 5, M5) are deferred (owner ruling D4).
"""
import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest import mock
from uuid import uuid4

from baton_v12 import mail
from baton_v12.authority import Authority
from baton_v12.authority.identity import derived
from baton_v12.job_manager import mail_delivery, native_handoffs, work_views
from baton_v12.provider_policy import conversation
from tools import instance, instance_import, job_tui, mail_command, mail_intake
from tests.tools import instance_dump_fixture, test_job_tui, test_mail_intake, test_mail_running_job as running, test_mail_send, test_terminal_job_archive
from tests.tools import test_native_handoffs as composed_fixture

AT = "2026-12-24T10:00:00.000Z"


run_mail = test_mail_send.run_mail


class Team:
    """One team's instance: its name, selector, stores and mailbox."""

    def __init__(self, name, selector, owned, mailbox):
        self.name, self.selector, self.owned, self.mailbox = name, selector, owned, mailbox

    @property
    def store(self):
        return self.owned["authority_store"]

    def mail(self, *argv, at=AT):
        return run_mail(self.selector, *argv, at=at)

    def send(self, to, subject, body, *argv, request=None, at=AT):
        """`mail send` to team TO; (request id, message id, output)."""
        request = request or str(uuid4())
        said = self.mail("send", "--to", to, "--subject", subject, "--body", body, *argv, "--request-id", request, at=at)
        return request, derived(request, "mail"), said

    def receive(self):
        """The serving manager's intake (`test_mail_intake.manager_receive`: it reads nothing, 0BG)."""
        return test_mail_intake.manager_receive(self.selector, AT)

    def mail_jobs(self):
        return test_mail_intake.mail_jobs(self.store)

    def records(self, work, thread_id):
        """Line 1 of each mail post of THREAD_ID on WORK, in order."""
        return test_mail_intake.rows(self.store, work, thread_id)

    def file(self, directory, message_id):
        return test_mail_send.MailCase.file(self.mailbox, directory, mail.message_file(message_id))

    def holders(self, thread_id):
        with Authority.open_readonly(self.store) as authority:
            return authority.work_of_thread(mail.thread_name(thread_id))

    def envelope(self, directory, message_id):
        return mail.parse_envelope(self.file(directory, message_id), mail_command._team_name)


class Display:
    """092 M4 (Job 0AJ): what one instance shows of its mail, each surface read through the product from the one
    published instance and per-Job `mail` members: direct `status` and `status --json` (the installed
    `status --instance`, `test_terminal_job_archive.installed_command`), the publisher's warm reader (`--serve-reads`,
    `test_mail_intake.publisher_reads`) writing the published document, and the TUI over that published file with the
    instance's own discussion reader (`job_status.source`, as the stack builds it for the TUI): its Jobs list MAIL
    column, header, `f` filter and Messages tab, rendered by its own `Session.frame` with no terminal. The list, header,
    `f` and the Messages tab's count read the published snapshot (0AF; MAIL.md, "Published and live counts")."""

    def __init__(self, case, selector):
        self.case, self.selector = case, selector
        self.text = self.status()
        self.document = json.loads(self.status("--json"))
        settings = instance.settings(instance.read(selector))
        # The publisher's own place (`stack.snapshot_path`), so a whole-instance export classifies it (DERIVED).
        from tools import stack
        state = instance.layout(instance.read(selector)["destination"])["state"]
        os.makedirs(state, exist_ok=True)  # as the stack does when it starts: an imported instance has carried none
        place = str(stack.snapshot_path(state))
        self.published, self.session = test_mail_intake.published_session(case, settings, place)

    def status(self, *argv):
        """The installed `status --instance` of this instance, with ARGV: its output."""
        code, out, err = test_terminal_job_archive.installed_command("status", "--instance", self.selector, *argv)
        self.case.assertEqual(code, 0, err)
        return out

    @property
    def member(self):
        """The instance `mail` member, the same in `status --json` and the published document."""
        self.case.assertEqual(self.document.get("mail"), self.published.get("mail"))
        return self.published.get("mail")

    def line(self):
        """`status`'s one `mail` line without its label; None without one."""
        said = [one[len("mail       "):] for one in self.text.splitlines() if one.startswith("mail       ")]
        self.case.assertLessEqual(len(said), 1, self.text)
        return said[0] if said else None

    def mail_of(self, work):
        """Job WORK's `mail` member, the same in `status --json` and the published document; 0C1: its replies owed
        as their count (`owed_of` gives them whole)."""
        held = self.owed_of(work)
        return dict(held, owed=len(held["owed"])) if held and "owed" in held else held

    def owed_of(self, work):
        held = [work_views.works_by_id(one).get(work, {}).get("mail") for one in (self.document, self.published)]
        self.case.assertEqual(held[0], held[1], work)
        return held[1]

    def frame(self):
        return self.session.frame(40, 200)

    def head(self):
        """The TUI page header's row 2, its words."""
        return " ".join(self.frame().lines[1].split())

    def names(self):
        return [one[1]["job_name"] for one in self.session.view.jobs]

    def rows(self):
        """{Job name: its MAIL cell} of the TUI Jobs list as painted; {} without a list. 0BL (owner 2026-12-25: "we
        should not blink forever"): each Display is a TUI opened on the published file, so the mail it finds standing
        blinks nothing -- no row and no cell (a count change's cue is pinned by `test_job_tui.MailColumn`)."""
        painted = self.frame()
        self.case.assertEqual((painted.blinking, painted.pulse), ((), ()), "0BL: standing mail never blinks")
        titles = [number for number, one in enumerate(painted.lines) if one.startswith("  ID ")]
        if not titles:
            return {}
        header = painted.lines[titles[0]]
        # The MAIL column's display column (`job_tui.cells`): a row with wide characters before it holds the cell at a
        # smaller character offset than the header does.
        column = job_tui.cells(header[:header.find("MAIL")]) if "MAIL" in header else None
        shown = {}
        for name in self.names():
            # 0C1: a sub-row (a reply owed names its subject) is not the Job's row.
            (row,) = [number for number, one in enumerate(painted.lines) if number > titles[0] and " " + name + " " in one
                      and job_tui.SUB_ROW not in one]
            line = painted.lines[row]
            if column is None:
                shown[name] = ""
                continue
            at = next(index for index in range(len(line) + 1) if job_tui.cells(line[:index]) >= column)
            shown[name] = line[at:].split("  ")[0].strip()
        return shown

    def for_us(self):
        """The Job names the TUI's `f` lists (then `f` again)."""
        self.session.key("for-us")
        listed = self.names()
        self.session.key("for-us")
        return listed

    def messages(self, name):
        """Job NAME's Details on their Messages tab, read as the TUI reads them: the painted lines' words."""
        for _ in range(len(self.session.view.jobs) + 1):
            painted = self.frame()
            if painted.selected is not None and " " + name + " " in painted.lines[painted.selected]:
                break
            self.session.key("down")
        self.session.key("open")
        test_job_tui.read(self.session)
        self.session.key("tab-2")
        lines = [" ".join(one.split()) for one in self.frame().lines]
        # 0BK: the list above shows one row per message, the pane below the selected one in full; each message's
        # head (from, to, its ids and its mark) is read by selecting it in turn, one joined line per message.
        self.session.key("home")
        heads = []
        while True:
            painted = self.frame().lines
            pane = painted[next(at for at, line in enumerate(painted) if line and set(line) <= {"-", "="}) + 1:]
            heads.append(" ".join(" ".join(pane[:pane.index("")]).split()))
            chosen = self.session.state.message_id
            self.session.key("down")
            if self.session.state.message_id == chosen:
                break
        self.session.key("back")
        return lines + heads


def member(team, waiting_intake=0, unconfirmed=0, for_us=0, jobs=0, waiting=0, owed=0):
    """An instance `mail` member as the shared status read composes it (no bad entries, no held Run); 0C1: `owed`
    only when we owe replies."""
    return dict(team=team, waiting_intake=waiting_intake, bad=0, unconfirmed=unconfirmed, for_us=for_us, jobs=jobs,
                waiting=waiting, held_unhandled=0, **({"owed": owed} if owed else {}))


class Instances(test_mail_send.MailCase):
    """Team alpha on the fixture's installed instance, team beta on a second installation under the case's root.
    Both instances have mail set up in the one shared registry."""

    stack = test_mail_intake.Recording.stack

    def setUp(self):
        super().setUp()
        self.alpha = self.team("alpha")
        self.beta = self.install("beta-deployment", "beta")

    def team(self, name):
        selector = instance.layout(self.state)["instance"]
        run_mail(selector, "setup", "--team", name, "--project", self.creation_project)
        return Team(name, selector, dict(self.owned), os.path.join(self.config_root, "mail", "mailboxes", name))

    def install(self, folder, name=None):
        """Another installation of this release under the case's root, its own stores (its mail set up for NAME)."""
        self.state = os.path.join(self.root, folder, "instance")
        self.persisted_identity(self.config["authority_uuid"])
        self.installed(jobs=[], line_declared_base="a" * 40, canonical_target_id="target-1")
        if name is None:
            return instance.layout(self.state)["instance"]
        held = self.team(name)
        self.assertNotEqual(held.store, self.alpha.store)
        return held

    def display(self, team):
        return Display(self, team.selector)

    def moved(self, old, folder):
        """THE MOVE (INSTALL.md, "Move to a later release"; Job 0DY S5): OLD exported, moved aside and imported at its
        own destination (`instance_dump_fixture.moved`), its mail setup with it. The Team, at the same selector."""
        instance_dump_fixture.moved(self, old.selector, os.path.join(self.root, folder))
        return Team(old.name, old.selector, old.owned, old.mailbox)


class Exchange(Instances):
    def test_five_questions_are_answered_by_one_reply_and_each_side_holds_the_whole_exchange(self):
        # ALPHA ASKS FIVE QUESTIONS: the first send captures its conversation Job, the others continue its thread.
        # 0C1: questions ask for answers (--reply-required); only such messages wait and are owed.
        first, asked, _ = self.alpha.send("beta", "Five questions", "Q1: which format?", "--reply-required")
        (ours,) = self.alpha.mail_jobs()
        thread = derived(first, "thread")
        questions = [asked] + [self.alpha.send("beta", "Five questions", "Q" + str(number) + "?", "--job", ours, "--reply-required",
                                               "--thread", thread, at="2026-12-24T10:00:0" + str(number) + ".000Z")[1]
                               for number in range(2, 6)]
        self.assertEqual(sorted(mail.entries(self.beta.mailbox, mail.NEW)), sorted(questions))
        self.assertEqual(sorted(mail.entries(self.alpha.mailbox, mail.SENT)), sorted(questions))
        # M4 DISPLAY: alpha's Job waits on five answers; beta's mailbox holds five not yet received and no Job.
        seen = self.display(self.alpha)
        self.assertEqual((seen.member, seen.mail_of(ours)), (member("alpha", waiting=5), dict(total=5, new=0, waiting=5, waiting_on={"beta": 5})))
        self.assertEqual(seen.line(), "team alpha; 0 for us in 0 Jobs; 5 waiting for other teams")
        self.assertIn("  Mail: 5 messages, 5 waiting for the other team\n", seen.text)
        self.assertEqual(seen.rows(), {"Five questions": "5/0"})
        self.assertNotIn("for us", seen.head())
        seen = self.display(self.beta)
        self.assertEqual(seen.member, member("beta", waiting_intake=5))
        self.assertEqual(seen.line(), "team beta; 0 for us in 0 Jobs; 0 waiting for other teams; 5 waiting intake")
        self.assertIn("· 5 waiting intake |", seen.head())
        self.assertEqual(seen.rows(), {})
        # BETA RECEIVES: one new parked Job titled with the subject holds all five, in the order they were written.
        said = self.beta.receive()
        self.assertEqual(said.count("  recorded  from alpha"), 5, said)
        (theirs,) = self.beta.mail_jobs()
        with Authority.open_readonly(self.beta.store) as authority:
            capture, row = authority.work_capture(theirs), authority.project_work(theirs)
        self.assertEqual((capture["display_name"], capture["labels"], row["phase"]), ("Five questions", ["later", "mail"],
                                                                                     "parked"))
        self.assertEqual([one["message_id"] for one in self.beta.records(theirs, thread)], questions)
        self.assertEqual(mail.turn(self.beta.records(theirs, thread))["for_us"], questions)
        # M4 DISPLAY: five new for us on beta's one Job -- `status`, its `--for-us`, the TUI list, its
        # header, its `f` filter and the Job's Messages tab, each message tagged with its id, its thread and its turn.
        seen = self.display(self.beta)
        self.assertEqual((seen.member, seen.mail_of(theirs)), (member("beta", for_us=5, jobs=1, owed=5), dict(total=5, new=5, waiting=0, owed=5)))
        self.assertEqual(seen.line(), "team beta; 5 for us in 1 Job; 5 replies owed; 0 waiting for other teams")
        self.assertIn("  Mail: 5 messages, 5 new for us, 5 replies owed\n", seen.text)
        # 0C1: each reply owed is an act due, among the Job's attention lines.
        for number in range(1, 6):
            self.assertEqual(seen.text.count("  reply owed to alpha: Five questions (mail #" + str(number) + ", since "), 1, seen.text)
        self.assertIn("Five questions", seen.status("--for-us"))
        self.assertEqual(seen.rows(), {"Five questions": "5/5 REPLY"})
        self.assertIn("· 5 for us |", seen.head())
        self.assertEqual(seen.for_us(), ["Five questions"])
        shown = seen.messages("Five questions")
        self.assertIn("[1 Phases][2 Messages 5/5 REPLY]", shown)
        for one in questions:
            self.assertEqual(sum("from alpha to beta · mail" in line and "Message " + one + " · thread " + thread in line and "Mark: REPLY mail #" in line
                                 for line in shown), 1, (one, shown))
        # ONE REPLY ANSWERS ALL FIVE, from beta's Job.
        _, reply, _ = self.beta.send("alpha", "Five questions", "Answers to all five", "--job", theirs, "--reply-required",
                                     *[word for one in questions for word in ("--reply-to", one)],
                                     at="2026-12-24T11:00:00.000Z")
        # Alpha's Job still counts 5/0 until alpha receives the reply, which waits as alpha's intake.
        sender = self.display(self.alpha)
        self.assertEqual((sender.member, sender.rows()), (member("alpha", waiting_intake=1, waiting=5), {"Five questions": "5/0"}))
        # PUBLISHED AND LIVE (MAIL.md "Published and live counts"; 0AF: the TUI reads only the snapshot): until the next
        # publication the list, header, `f` and the Messages tab all still read the published 5/5; the next publication
        # says the reply answered all (Messages T/N: the Job's MAIL total/new).
        self.assertEqual((seen.rows(), seen.for_us()), ({"Five questions": "5/5 REPLY"}, ["Five questions"]))
        self.assertIn("[1 Phases][2 Messages 5/5 REPLY]", seen.messages("Five questions"))
        seen = self.display(self.beta)
        self.assertEqual((seen.rows(), seen.for_us()), ({"Five questions": "6/0"}, []))
        self.assertIn("[1 Phases][2 Messages 6/0]", seen.messages("Five questions"))
        envelope = self.beta.envelope(mail.SENT, reply)
        self.assertEqual((envelope["thread_id"], envelope["in_reply_to"], envelope["from"]),
                         (thread, questions, {"team": "beta", "job": theirs}))
        self.assertIn("  recorded  from beta on Job ", self.alpha.receive())
        # BOTH SIDES HOLD THE WHOLE EXCHANGE, on one Job each, and agree on whose turn it is.
        self.assertEqual(self.alpha.holders(thread), [ours])
        self.assertEqual(self.beta.holders(thread), [theirs])
        ids = questions + [reply]
        for side, work, directions in ((self.alpha, ours, ["out"] * 5 + ["in"]), (self.beta, theirs, ["in"] * 5 + ["out"])):
            rows = side.records(work, thread)
            self.assertEqual([(one["message_id"], one["dir"]) for one in rows], list(zip(ids, directions)), side.name)
        alpha, beta = mail.turn(self.alpha.records(ours, thread)), mail.turn(self.beta.records(theirs, thread))
        self.assertEqual((alpha["for_us"], alpha["waiting"], alpha["closed"]), ([reply], [], False))
        self.assertEqual((beta["for_us"], beta["waiting"], beta["closed"]), ([], [reply], False))
        self.assertEqual(sorted(mail.entries(self.alpha.mailbox, mail.DONE)), [reply])
        self.assertEqual(sorted(mail.entries(self.beta.mailbox, mail.DONE)), sorted(questions))
        for side in (self.alpha, self.beta):
            self.assertEqual(mail.entries(side.mailbox, mail.NEW), [])
            self.assertEqual(mail.entries(side.mailbox, mail.OUTGOING), [])
        # M4 DISPLAY, BOTH SIDES AGREE: the reply is new for alpha; beta's is answered and its
        # reply waits for alpha; each Messages tab says which questions were answered.
        seen = self.display(self.alpha)
        self.assertEqual((seen.member, seen.mail_of(ours)), (member("alpha", for_us=1, jobs=1, owed=1), dict(total=6, new=1, waiting=0, owed=1)))
        self.assertEqual(seen.line(), "team alpha; 1 for us in 1 Job; 1 reply owed; 0 waiting for other teams")
        self.assertIn("  Mail: 6 messages, 1 new for us, 1 reply owed\n", seen.text)
        self.assertEqual(seen.rows(), {"Five questions": "6/1 REPLY"})
        self.assertIn("· 1 for us |", seen.head())
        self.assertEqual(seen.for_us(), ["Five questions"])
        shown = seen.messages("Five questions")
        self.assertIn("[1 Phases][2 Messages 6/1 REPLY]", shown)
        self.assertEqual(sum("from alpha to beta · mail" in line and "Mark: answered" in line for line in shown), 5, shown)
        self.assertEqual(sum("from beta to alpha · mail" in line and "Message " + reply + " · thread " + thread in line and "Mark: REPLY mail #" in line
                             for line in shown), 1)
        seen = self.display(self.beta)
        self.assertEqual((seen.member, seen.mail_of(theirs)), (member("beta", waiting=1), dict(total=6, new=0, waiting=1, waiting_on={"alpha": 1})))
        self.assertEqual(seen.line(), "team beta; 0 for us in 0 Jobs; 1 waiting for other teams")
        self.assertIn("  Mail: 6 messages, 1 waiting for the other team\n", seen.text)
        self.assertEqual(seen.rows(), {"Five questions": "6/0"})
        self.assertNotIn("for us", seen.head())
        self.assertEqual(seen.for_us(), [])
        self.assertIn("  No Jobs with new mail for us (status without --for-us lists every Job)\n", seen.status("--for-us"))
        shown = seen.messages("Five questions")
        self.assertIn("[1 Phases][2 Messages 6/0]", shown)
        self.assertEqual(sum("from alpha to beta · mail" in line and "Mark: answered" in line for line in shown), 5, shown)
        self.assertEqual(sum("from beta to alpha · mail" in line and "Message " + reply + " · thread " + thread in line
                             and "Mark: waiting for alpha" in line for line in shown), 1)
        # 0B0/0BG, A CLOSING REPLY (MAIL.md "What each side sees"): alpha answers and closes; a closed thread has
        # nothing waiting on either side, and the closing reply is new for beta until beta reads it (`mail show`).
        _, closing, _ = self.alpha.send("beta", "Five questions", "Thanks, all clear", "--job", ours, "--reply-to", reply,
                                        "--closes", at="2026-12-24T12:00:00.000Z")
        seen = self.display(self.alpha)
        self.assertEqual((seen.member, seen.mail_of(ours)), (member("alpha"), dict(total=7, new=0, waiting=0)))
        self.assertEqual(seen.line(), "team alpha; 0 for us in 0 Jobs; 0 waiting for other teams")
        self.assertEqual(seen.rows(), {"Five questions": "7/0"})
        self.assertEqual(self.display(self.beta).member, member("beta", waiting_intake=1, waiting=1))
        self.assertIn("  recorded  from alpha on Job ", self.beta.receive())
        seen = self.display(self.beta)
        self.assertEqual((seen.member, seen.mail_of(theirs)), (member("beta", for_us=1, jobs=1), dict(total=7, new=1, waiting=0)))
        self.assertEqual(seen.line(), "team beta; 1 for us in 1 Job; 0 waiting for other teams")
        self.assertEqual((seen.rows(), seen.for_us()), ({"Five questions": "7/1"}, ["Five questions"]))
        self.assertIn("[1 Phases][2 Messages 7/1]", seen.messages("Five questions"))
        # 0BK: the Messages tab opens on the newest message new for us -- the closing reply -- in full below the list.
        shown = seen.messages("Five questions")
        self.assertEqual(sum(line.startswith("Message " + closing + " · thread " + thread) for line in shown), 1, shown)
        self.assertEqual(sum(line.startswith("Mark: new · fyi · closes the thread") for line in shown), 1, shown)
        # Views read nothing: the displays above left it new. `mail show --job` reads it.
        self.assertEqual(self.display(self.beta).mail_of(theirs), dict(total=7, new=1, waiting=0))
        self.assertIn(closing, self.beta.mail("show", "--job", theirs))
        seen = self.display(self.beta)
        shown = seen.messages("Five questions")      # 0BK: opens on the newest message, the closing reply, now read
        self.assertEqual(sum(line.startswith("Message " + closing + " · thread " + thread) for line in shown), 1, shown)
        self.assertEqual(sum(line.startswith("Mark: fyi · closes the thread") for line in shown), 1, shown)
        # Join 0BG+0BK: a read mark is bookkeeping in the thread, never listed as a message.
        self.assertFalse(any("baton.mail-read" in line or line.startswith("8 ") or line.startswith("> 8 ") for line in shown), shown)
        self.assertEqual((seen.member, seen.mail_of(theirs)), (member("beta"), dict(total=7, new=0, waiting=0)))
        self.assertEqual(seen.line(), "team beta; 0 for us in 0 Jobs; 0 waiting for other teams")
        self.assertEqual((seen.rows(), seen.for_us()), ({"Five questions": "7/0"}, []))
        self.assertTrue(all(mail.turn(side.records(work, thread))["closed"]
                            for side, work in ((self.alpha, ours), (self.beta, theirs))))
        self.assertEqual(self.alpha.records(ours, thread)[-1]["message_id"], closing)

    @staticmethod
    def named_jobs(team):
        """{title: Job} of TEAM's mail Jobs."""
        with Authority.open_readonly(team.store) as authority:
            return {authority.work_capture(work)["display_name"]: work for work in team.mail_jobs()}

    def decisions(self, team, work):
        """`job decisions J` on TEAM's instance, as installed: its JSON answer."""
        code, out, err = test_terminal_job_archive.installed_command("job", "decisions", work, "--instance", team.selector)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_an_fyi_read_owes_nothing_and_a_reply_required_message_is_owed_until_answered(self):
        """0C1 (owner 2026-12-25): every message is FYI (the default) or REPLY NEEDED (`--reply-required`). An FYI is
        new for its receiver until read, then nothing, and waits for nobody on its sender; a reply-required message is
        owed by its receiver -- an act due: status's attention lines, `job decisions` with its exact reply, the TUI
        row's sub-row, `REPLY` in the MAIL cell and the Messages mark -- read or not, until a reply of ours answers it,
        and waits on its sender until then."""
        from tools import job_viewer, status_wait
        _, tip, _ = self.alpha.send("beta", "A tip", "Use --jobs 4.")
        _, question, _ = self.alpha.send("beta", "Which format", "JSON or CSV?", "--reply-required", at="2026-12-24T10:00:01.000Z")
        named = self.named_jobs(self.alpha)
        tip_job, ours = named["A tip"], named["Which format"]
        seen = self.display(self.alpha)
        self.assertEqual((seen.member, seen.mail_of(tip_job), seen.mail_of(ours)),
                         (member("alpha", waiting=1), dict(total=1, new=0, waiting=0), dict(total=1, new=0, waiting=1, waiting_on={"beta": 1})))
        before = status_wait.facts(job_viewer.Snapshot(self.display(self.beta).published, received_at=0.0))
        said = self.beta.receive()
        self.assertIn(tip + "  recorded  from alpha on new parked Job", said)
        # `mail receive` follows each message with its head, opening with its kind (exact lines).
        lines = said.splitlines()
        for ident, word, subject in ((tip, "FYI", "A tip"), (question, "REPLY NEEDED", "Which format")):
            at = next(number for number, one in enumerate(lines) if one.startswith("message " + ident + "  recorded  "))
            self.assertEqual(lines[at + 1:at + 4], ["    " + word, "    Subject: " + subject, "    From alpha to beta"])
        jobs = self.named_jobs(self.beta)
        theirs = jobs["Which format"]
        seen = self.display(self.beta)
        # `status --until-change` wakes on the new reply-required message as on any new mail.
        self.assertIn("mail_new", [one["what"] for one in status_wait.changes(before, status_wait.facts(job_viewer.Snapshot(seen.published, received_at=0.0)))])
        self.assertEqual((seen.member, seen.mail_of(jobs["A tip"]), seen.mail_of(theirs)),
                         (member("beta", for_us=2, jobs=2, owed=1), dict(total=1, new=1, waiting=0), dict(total=1, new=1, waiting=0, owed=1)))
        self.assertEqual(seen.rows(), {"A tip": "1/1", "Which format": "1/1 REPLY"})
        # BETA READS BOTH (`mail show --job`): the head of each says its kind on its first line.
        for name, word in (("A tip", "FYI"), ("Which format", "REPLY NEEDED")):
            (thread,) = json.loads(self.beta.mail("show", "--job", jobs[name]))["threads"]
            (shown,) = thread["messages"]
            self.assertEqual((shown["kind"], shown["header"].split("\n")[0]), (word, word))
        # The FYI read is nothing on either side; the reply-required one is still owed, read or not.
        seen = self.display(self.beta)
        self.assertEqual((seen.member, seen.mail_of(jobs["A tip"]), seen.mail_of(theirs)),
                         (member("beta", for_us=1, jobs=1, owed=1), dict(total=1, new=0, waiting=0), dict(total=1, new=1, waiting=0, owed=1)))
        since = self.alpha.envelope(mail.SENT, question)["created_at"]
        line = "reply owed to alpha: Which format (mail #1, since " + since + ")"
        self.assertIn("\n  " + line + "\n", seen.text)
        self.assertEqual(seen.rows(), {"A tip": "1/0", "Which format": "1/1 REPLY"})
        painted = seen.frame().lines
        self.assertEqual(sum(one.strip() == job_tui.SUB_ROW + line for one in painted), 1, painted)
        marks = seen.messages("Which format")
        self.assertTrue(any("Message " + question in one and "Mark: REPLY mail #" in one for one in marks), marks)
        tip_marks = self.display(self.beta).messages("A tip")
        self.assertTrue(any("Message " + tip in one and "Mark: fyi ·" in one for one in tip_marks), tip_marks)
        decided = self.decisions(self.beta, theirs)
        self.assertEqual([one["line"] for one in decided["replies_owed"]], [line])
        self.assertIn(line, decided["due"])
        # Review r1: the reply IS the owner's act here, never "no owner act is due" beside it.
        self.assertEqual(decided["owner_action"], "owner-decision")
        self.assertTrue(decided["due"].startswith("Job " + decided["job"]["display_id"] + " owes 1 reply owed: "), decided["due"])
        (command,) = [one["command"] for one in decided["reply_exits"]]
        self.assertEqual(command[command.index("--reply-to") + 1], question)
        self.assertEqual((command[command.index("--to") + 1], command[command.index("--job") + 1]), ("alpha", decided["job"]["display_id"]))
        self.assertNotIn("--reply-required", command)
        self.assertNotIn("replies_owed", self.decisions(self.beta, jobs["A tip"]))
        seen = self.display(self.alpha)
        self.assertEqual((seen.mail_of(tip_job), seen.mail_of(ours)), (dict(total=1, new=0, waiting=0), dict(total=1, new=0, waiting=1, waiting_on={"beta": 1})))
        # BETA ANSWERS IT (an FYI reply on that message): nothing is owed any more; alpha waits until it receives it.
        _, answer, _ = self.beta.send("alpha", "Which format", "JSON.", "--job", theirs, "--reply-to", question, at="2026-12-24T11:00:00.000Z")
        seen = self.display(self.beta)
        self.assertEqual((seen.member, seen.mail_of(theirs), seen.rows()),
                         (member("beta"), dict(total=2, new=0, waiting=0), {"A tip": "1/0", "Which format": "2/0"}))
        self.assertNotIn("reply owed", seen.text)
        self.assertNotIn("replies_owed", self.decisions(self.beta, theirs))
        self.assertEqual(self.display(self.alpha).mail_of(ours), dict(total=1, new=0, waiting=1, waiting_on={"beta": 1}))
        self.assertIn(answer + "  recorded  from beta on Job ", self.alpha.receive())
        seen = self.display(self.alpha)
        self.assertEqual((seen.member, seen.mail_of(ours)), (member("alpha", for_us=1, jobs=1), dict(total=2, new=1, waiting=0)))
        self.alpha.mail("show", "--job", ours)
        self.assertEqual(self.display(self.alpha).member, member("alpha"))

    def test_an_idle_team_is_registered_when_its_manager_starts_serving_and_then_receives(self):
        place = os.path.join(self.config_root, "mail", "registry")
        entries = lambda: {name[:-5]: json.loads(Path(place, name).read_bytes()) for name in sorted(os.listdir(place))}
        before = entries()
        self.assertEqual(sorted(before), ["alpha", "beta"])
        self.assertEqual(self.beta.mail_jobs(), [])
        # BETA'S MANAGER STARTS SERVING with no Job and no mail: its entry is rewritten, seen now; alpha's is untouched.
        deployment = instance.layout(instance.read(self.beta.selector)["destination"])["deployment"]
        written = mail_command.serving_registration(deployment, clock=lambda: "2026-12-25T08:00:00.000Z")
        after = entries()
        self.assertEqual(after["beta"], written)
        self.assertEqual((written["seen_at"], written["instance"], written["mailbox"]),
                         ("2026-12-25T08:00:00.000Z", self.beta.selector, self.beta.mailbox))
        self.assertEqual(after["alpha"], before["alpha"])
        listed = self.alpha.mail("list")
        self.assertIn("  beta  last read never  mailbox " + self.beta.mailbox + "  instance " + self.beta.selector
                      + "  seen 2026-12-25T08:00:00.000Z", listed)
        # M4 DISPLAY of the idle team: its mail line, no count of any Job.
        seen = self.display(self.beta)
        self.assertEqual((seen.member, seen.line(), seen.rows()), (member("beta"), "team beta; 0 for us in 0 Jobs; 0 waiting for other teams", {}))
        # The idle team takes alpha's first message on a new parked Job.
        _, message_id, _ = self.alpha.send("beta", "Hello", "Are you there?")
        self.assertEqual(self.display(self.beta).member, member("beta", waiting_intake=1))
        self.assertIn(message_id + "  recorded  from alpha on new parked Job", self.beta.receive())
        (work,) = self.beta.mail_jobs()
        self.assertEqual([one["message_id"] for one in self.beta.records(work, self.alpha.envelope(mail.SENT, message_id)
                                                                         ["thread_id"])], [message_id])
        seen = self.display(self.beta)
        self.assertEqual((seen.member, seen.mail_of(work)), (member("beta", for_us=1, jobs=1), dict(total=1, new=1, waiting=0)))
        self.assertEqual((seen.line(), seen.rows()), ("team beta; 1 for us in 1 Job; 0 waiting for other teams", {"Hello": "1/1"}))
        self.assertIn("[1 Phases][2 Messages 1/1]", seen.messages("Hello"))

    def test_an_interrupted_send_is_received_once_with_the_bytes_it_recorded(self):
        # (a) Stopped after recording, before publication: alpha says "publication not confirmed"; beta holds nothing.
        request = str(uuid4())
        message_id = derived(request, "mail")
        with mock.patch.object(mail, "publish", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(Exception):
                self.alpha.send("beta", "Interrupted", "Kept before publication", request=request)
        kept = self.alpha.file(mail.OUTGOING, message_id)
        self.assertIn(message_id + "  publication not confirmed  to beta", self.alpha.mail("list"))
        self.assertEqual(mail.entries(self.beta.mailbox, mail.NEW), [])
        # M4 DISPLAY: alpha's Job already holds the message, and its mailbox says the publication is not confirmed.
        (ours,) = self.alpha.mail_jobs()
        seen = self.display(self.alpha)
        # 0C1: an FYI waits for nobody.
        self.assertEqual((seen.member, seen.mail_of(ours)), (member("alpha", unconfirmed=1), dict(total=1, new=0, waiting=0)))
        self.assertEqual(seen.line(), "team alpha; 0 for us in 0 Jobs; 0 waiting for other teams; 1 publication not confirmed")
        self.assertEqual(self.display(self.beta).member, member("beta"))
        self.assertIn("no message waits for team beta", self.beta.receive())
        # The rerun, an hour later, publishes the recorded bytes into beta's new/ and records nothing twice.
        self.alpha.send("beta", "Interrupted", "Kept before publication", request=request, at="2026-12-24T11:00:00.000Z")
        self.assertEqual(self.beta.file(mail.NEW, message_id), kept)
        self.assertEqual(self.alpha.mail_jobs(), [ours])
        self.assertEqual(self.display(self.alpha).member, member("alpha"))
        self.assertEqual(self.display(self.beta).member, member("beta", waiting_intake=1))
        thread = mail.parse_envelope(kept, mail_command._team_name)["thread_id"]
        self.assertEqual([one["message_id"] for one in self.alpha.records(ours, thread)], [message_id])
        # (b) Stopped before recording: nothing anywhere but alpha's outgoing/ copy, and the manager's settlement
        # leaves it to the send's own rerun; the rerun records and publishes it once. Written half an hour after the
        # first, so beta records the two in that order whatever their file times.
        early = str(uuid4())
        with self.stopped_before_recording(), self.assertRaises(OSError):
            self.alpha.send("beta", "Interrupted", "Second, before recording", "--job", ours, "--thread", thread,
                            request=early, at="2026-12-24T10:30:00.000Z")
        self.assertEqual([state for kind, _, state, _ in mail_intake.run(self.alpha.selector, clock=lambda: AT,
                                                                         outgoing_age=0) if kind == "out"],
                         ["unrecorded"])
        self.alpha.send("beta", "Interrupted", "Second, before recording", "--job", ours, "--thread", thread,
                        request=early, at="2026-12-24T11:30:00.000Z")
        self.assertEqual(self.alpha.envelope(mail.SENT, derived(early, "mail"))["created_at"], "2026-12-24T10:30:00.000Z")
        # BETA RECEIVES BOTH ONCE, on one Job, and a second receive changes nothing.
        said = self.beta.receive()
        self.assertEqual(said.count("  recorded  from alpha"), 2, said)
        (theirs,) = self.beta.mail_jobs()
        both = [message_id, derived(early, "mail")]
        self.assertEqual([one["message_id"] for one in self.beta.records(theirs, thread)], both)
        self.assertIn("no message waits for team beta", self.beta.receive())
        self.assertEqual(sorted(mail.entries(self.beta.mailbox, mail.DONE)), sorted(both))
        self.assertEqual(sorted(mail.entries(self.alpha.mailbox, mail.SENT)), sorted(both))
        self.assertEqual(mail.entries(self.alpha.mailbox, mail.OUTGOING), [])
        # M4 DISPLAY: each message counted once on each side.
        seen = self.display(self.alpha)
        self.assertEqual((seen.member, seen.mail_of(ours), seen.rows()), (member("alpha"), dict(total=2, new=0, waiting=0),
                                                                          {"Interrupted": "2/0"}))
        self.assertIn("[1 Phases][2 Messages 2/0]", seen.messages("Interrupted"))
        seen = self.display(self.beta)
        self.assertEqual((seen.member, seen.mail_of(theirs), seen.rows()), (member("beta", for_us=2, jobs=1), dict(total=2, new=2, waiting=0),
                                                                            {"Interrupted": "2/2"}))
        self.assertIn("[1 Phases][2 Messages 2/2]", seen.messages("Interrupted"))


class Move(Instances):
    def test_an_interrupted_receive_across_a_move_gives_one_job_and_one_post_and_the_reply_comes_back(self):
        # ALPHA SENDS THREE MESSAGES to beta, each on its own new conversation (three Jobs on alpha).
        sent = [self.alpha.send("beta", subject, body, at="2026-12-24T10:00:0" + str(number) + ".000Z")[1]
                for number, (subject, body) in enumerate((("Recorded", "Recorded before the move"),
                                                          ("Unrecorded", "Not recorded before the move"),
                                                          ("Waiting", "Still in new/ at the move")))]
        recorded, unrecorded, waiting = sent
        threads = {one: self.alpha.envelope(mail.SENT, one)["thread_id"] for one in sent}
        # BETA'S INTAKE IS INTERRUPTED: the first stops after its transaction (before its file moves to done/), the
        # second before its transaction; the third is never read before the move.
        real_settle, real_record = mail.settle, mail_intake.record

        def settle(mailbox, message_id, target, reason=None):
            if message_id == recorded:
                raise OSError(5, "stopped after the transaction")
            return real_settle(mailbox, message_id, target, reason)

        def record(authority, owner, config, document, payload):
            if document["message_id"] == unrecorded:
                raise OSError(5, "stopped before the transaction")
            return real_record(authority, owner, config, document, payload)
        with mock.patch.object(mail_intake, "arrival_order", side_effect=[[recorded], [unrecorded]]):
            with mock.patch.object(mail, "settle", settle), self.assertRaises(OSError):
                self.beta.receive()
            with mock.patch.object(mail_intake, "record", record), self.assertRaises(OSError):
                self.beta.receive()
        self.assertEqual(len(self.beta.mail_jobs()), 1)
        (before,) = self.beta.holders(threads[recorded])
        self.assertEqual(self.beta.holders(threads[unrecorded]), [])
        self.assertEqual(sorted(mail.entries(self.beta.mailbox, mail.NEW)), sorted(sent))
        # M4 DISPLAY: the one recorded message counts on its Job; all three are still waiting intake.
        seen = self.display(self.beta)
        self.assertEqual((seen.member, seen.mail_of(before)), (member("beta", waiting_intake=3, for_us=1, jobs=1), dict(total=1, new=1, waiting=0)))
        self.assertEqual(seen.rows(), {"Recorded": "1/1"})
        # THE MOVE (Job 0DY S5): export, move aside, import at its own destination; its mail setup travels with it.
        moved = self.moved(self.beta, "beta-moved")
        (carried,) = moved.holders(threads[recorded])
        self.assertEqual(carried, before)
        self.assertEqual([row["message_id"] for row in moved.records(before, threads[recorded])], [recorded])
        # The old instance, moved aside, is never served again. Rule B (Job 0EI slice 6): its selector names the
        # instance where it lies, so the guard is ownership -- the team name names the imported instance, the aside
        # one owns none of the team's mail, and its intake reads nothing (every message stays for the live one).
        aside = instance.layout(instance.read(moved.selector)["destination"] + instance_import.ASIDE)
        self.assertIsNotNone(mail_command.owner_notice(instance.read(aside["instance"]), mail_command.configured(aside["destination"])))
        with self.assertRaisesRegex(mail_command.command_errors.CommandRefusal, "this instance does not own team beta's mail now"):
            test_mail_intake.manager_receive(aside["instance"], AT)
        self.assertEqual(sorted(mail.entries(self.beta.mailbox, mail.NEW)), sorted(sent))
        seen = self.display(moved)
        self.assertEqual((seen.member, seen.mail_of(before)), (member("beta", waiting_intake=3, for_us=1, jobs=1), dict(total=1, new=1, waiting=0)))
        self.assertEqual(seen.rows(), {"Recorded": "1/1"})
        # THE NEW INSTANCE RECEIVES: the recorded one only moves to done/, the others are recorded once each.
        said = moved.receive()
        self.assertIn(recorded + "  already  already recorded on Job", said)
        self.assertIn(unrecorded + "  recorded  from alpha on new parked Job", said)
        self.assertIn(waiting + "  recorded  from alpha on new parked Job", said)
        self.assertEqual(len(moved.mail_jobs()), 3)
        for one in sent:
            (holder,) = moved.holders(threads[one])
            self.assertEqual([(row["message_id"], row["dir"]) for row in moved.records(holder, threads[one])],
                             [(one, "in")], one)
        self.assertEqual(moved.holders(threads[recorded]), [before])
        self.assertEqual(sorted(mail.entries(moved.mailbox, mail.DONE)), sorted(sent))
        self.assertIn("no message waits for team beta", moved.receive())
        seen = self.display(moved)
        self.assertEqual(seen.member, member("beta", for_us=3, jobs=3))
        self.assertEqual(seen.line(), "team beta; 3 for us in 3 Jobs; 0 waiting for other teams")
        self.assertEqual(seen.rows(), {name: "1/1" for name in ("Recorded", "Unrecorded", "Waiting")})
        self.assertEqual(sorted(seen.for_us()), ["Recorded", "Unrecorded", "Waiting"])
        # THE REPLY FROM THE LOADED JOB reaches alpha's conversation Job, which holds the thread.
        _, reply, _ = moved.send("alpha", "Recorded", "Answered after our move", "--job", before, "--reply-to",
                                 recorded, at="2026-12-24T12:00:00.000Z")
        self.assertIn(reply + "  recorded  from beta on Job ", self.alpha.receive())
        (ours,) = self.alpha.holders(threads[recorded])
        self.assertEqual([(row["message_id"], row["dir"]) for row in self.alpha.records(ours, threads[recorded])],
                         [(recorded, "out"), (reply, "in")])
        self.assertEqual(self.alpha.envelope(mail.DONE, reply)["from"], {"team": "beta", "job": before})
        # M4 DISPLAY after the reply: answered on the moved instance, new on alpha's.
        seen = self.display(moved)
        self.assertEqual((seen.member, seen.mail_of(before)), (member("beta", for_us=2, jobs=2), dict(total=2, new=0, waiting=0)))
        self.assertEqual(seen.rows(), {"Recorded": "2/0", "Unrecorded": "1/1", "Waiting": "1/1"})
        self.assertEqual(sorted(seen.for_us()), ["Unrecorded", "Waiting"])
        self.assertIn("[1 Phases][2 Messages 2/0]", seen.messages("Recorded"))
        seen = self.display(self.alpha)
        self.assertEqual((seen.member, seen.mail_of(ours)), (member("alpha", for_us=1, jobs=1), dict(total=2, new=1, waiting=0)))
        self.assertEqual(seen.line(), "team alpha; 1 for us in 1 Job; 0 waiting for other teams")
        self.assertEqual(seen.rows(), {"Recorded": "2/1", "Unrecorded": "1/0", "Waiting": "1/0"})
        self.assertEqual(seen.for_us(), ["Recorded"])


# -- delivery to the receiving team's workers ------------------------------------------------------------------------


def sending_instance(case):
    """Team alpha on a really installed instance of its own, beside CASE's receiver: its own root and stores, and
    the HOME / XDG_CONFIG_HOME every later `mail` command of the case uses (one registry for both teams)."""
    held = test_mail_send.MailCase("runTest")
    held.setUp()
    case.addCleanup(held.doCleanups)
    return held, Instances.team(held, "alpha")


class StoppedReceiver(Instances):
    """0G9 (Drift 2026-12-27): beta's manager is not running (the real process records: none for beta) while alpha's
    runs (this process's own record), and alpha's question waits in beta's new/. Each side's status, TUI and `mail`
    commands say so -- beta AWAY with its exits, alpha's message sent but not received by beta, beta AWAY -- until
    beta's `mail receive` takes it."""

    def test_a_message_waiting_on_a_stopped_manager_is_said_on_both_sides_until_mail_receive(self):
        from tools import stack
        self.managers_serve = False
        root = instance.layout(instance.read(self.alpha.selector)["destination"])["state"]
        os.makedirs(root, exist_ok=True)
        stack.write_record(root, stack.MANAGER, {"schema": stack.SCHEMA, "pid": os.getpid(), "started_at": stack.started_at(os.getpid())})
        self.addCleanup(stack.clear_record, root, stack.MANAGER)
        away = mail_command.MANAGER_STOPPED
        _, asked, said = self.alpha.send("beta", "Which format?", "Q1", "--reply-required")
        self.assertIn("team beta is AWAY: " + away, said)
        # THE RECEIVER: AWAY, the message waiting in its mailbox, and the exits.
        seen = self.display(self.beta)
        self.assertEqual((seen.member["away"]["states"], seen.member["waiting_intake"]), ([mail.AWAY_STOPPED], 1))
        self.assertIn("this team is AWAY: " + away + "; other teams see this team AWAY", seen.text)
        self.assertIn("mail receive --instance " + self.beta.selector, seen.text)
        self.assertIn("· AWAY: not receiving · 1 waiting intake |", seen.head())
        # THE SENDER: sent, not received by beta, beta AWAY -- in status, its TUI header, `mail list` and `mail show`.
        seen = self.display(self.alpha)
        self.assertNotIn("away", seen.member)
        self.assertEqual(seen.member["unreceived"], [dict(message_id=asked, team="beta", subject="Which format?", sent_at=AT, away=away)])
        self.assertIn("           not received by beta (AWAY: " + away + "): Which format? (REPLY NEEDED, message " + asked, seen.text)
        self.assertIn("· 1 not received", seen.head())
        listed = self.alpha.mail("list")
        self.assertIn("\n  beta  AWAY: " + away + "  last read never  mailbox ", listed)
        self.assertIn("  " + asked + "  sent, not received yet (team beta is AWAY: " + away + ")  to beta", listed)
        self.assertEqual(json.loads(self.alpha.mail("show", asked))["receipt"], "not received yet (team beta is AWAY: " + away + ")")
        # BETA RECEIVES BY HAND: nothing waits; alpha's message is received, named nowhere.
        self.assertIn("  recorded  from alpha", self.beta.mail("receive"))
        seen = self.display(self.beta)
        self.assertEqual((seen.member["away"]["states"], seen.member["waiting_intake"]), ([mail.AWAY_STOPPED], 0))
        seen = self.display(self.alpha)
        self.assertNotIn("unreceived", seen.member)
        self.assertNotIn("not received", seen.head())
        # Review r1 #4: received, still unanswered: alpha's question still waits on beta, which is still AWAY.
        self.assertEqual(seen.member["waiting_away"], [dict(team="beta", away=away, waiting=1)])
        self.assertIn("waiting for team beta, which is AWAY: " + away + " (1 reply-required message of ours unanswered)", seen.text)
        self.assertIn("  " + asked + "  sent, received  to beta", self.alpha.mail("list"))

    def test_a_team_going_down_sets_away_and_every_sender_sees_it_and_its_last_read(self):
        """0F8 (owner 2026-12-27): beta's real `mail away` and its reads, alpha's real `mail send` and `mail list`:
        alpha sees beta's notice verbatim with its ages and when beta last read its mail ('never' first); the
        message is delivered all the same; beta's `mail receive` moves its last read; `mail away --clear` ends it."""
        _, _, said = self.alpha.send("beta", "Hello", "b")
        self.assertIn("team beta last read never\n", said)
        self.assertIn("  recorded  from alpha", self.beta.mail("receive", at="2026-12-24T09:00:00.000Z"))
        text = "Down for the 14.15 move.\nAsk team alpha's human meanwhile."
        self.beta.mail("away", "--message", text, "--until", "2026-12-24T12:00Z", at="2026-12-24T09:30:00.000Z")
        _, asked, said = self.alpha.send("beta", "Which format?", "Q1", "--reply-required")
        self.assertIn("team beta is AWAY: away since 2026-12-24T09:30:00.000Z (30m00s ago), until 2026-12-24T12:00:00.000Z "
                      "(in 2h00m): " + text + "; the message waits in its mailbox until it is received\n"
                      "team beta last read 2026-12-24T09:00:00.000Z (1h00m ago)\n", said)
        self.assertIn("  beta  AWAY: away since 2026-12-24T09:30:00.000Z (30m00s ago), until 2026-12-24T12:00:00.000Z (in "
                      "2h00m): " + text + "  last read 2026-12-24T09:00:00.000Z (1h00m ago)  mailbox", self.alpha.mail("list"))
        self.assertIn(asked, mail.entries(mail_command.configured(instance.read(self.beta.selector)["destination"])["mailbox"], mail.NEW))
        self.beta.mail("receive", at="2026-12-24T09:50:00.000Z")
        self.beta.mail("away", "--clear")
        _, _, said = self.alpha.send("beta", "Back?", "b")
        self.assertNotIn("AWAY", said)
        self.assertIn("team beta last read 2026-12-24T09:50:00.000Z (10m00s ago)\n", said)


class Broadcast(Instances):
    """089 (owner 2026-12-20, 2026-12-25, 2026-12-27): `mail send --to-all` sends the same message to every other team
    in the shared registry. Three installed instances (alpha, beta, gamma), each with its own `mail setup`, real
    `mail send` and intake; replies through the real `mail send --reply-to`."""

    def setUp(self):
        super().setUp()
        self.gamma = self.install("gamma-deployment", "gamma")

    def broadcast(self, request, *argv, at=AT, sender=None):
        """Alpha's (or SENDER's) `mail send --to-all` under REQUEST: (exit code, output, the refusal or None)."""
        out = io.StringIO()
        try:
            code = mail_command.main(["send", "--instance", (sender or self.alpha).selector, "--to-all", "--subject", "New policy",
                                      "--body", "Run the release gate before every merge.", *argv,
                                      "--request-id", request], stream=out, clock=lambda: at)
        except Exception as refusal:
            return None, out.getvalue(), refusal
        return code, out.getvalue(), None

    def copies(self, request):
        """{team: (message id, thread id)} of broadcast REQUEST's copies."""
        return {team: mail.broadcast_ids(request, team) for team in ("beta", "gamma")}

    def test_every_team_gets_its_own_copy_on_its_own_job_and_replies_come_back_to_its_thread(self):
        request = str(uuid4())
        code, said, refusal = self.broadcast(request, "--reply-required")
        self.assertEqual((code, refusal), (0, None), said)
        copies = self.copies(request)
        # THE SENDER: ONE conversation Job, one thread per receiving team, never one to itself.
        (ours,) = self.alpha.mail_jobs()
        with Authority.open_readonly(self.alpha.store) as authority:
            threads = sorted(one["thread"] for one in authority.work_discussion(ours)["threads"])
            capture = authority.work_capture(ours)
        self.assertEqual(threads, sorted(mail.thread_name(thread) for _, thread in copies.values()))
        self.assertEqual((capture["display_name"], capture["labels"]), ("New policy", ["later", "mail"]))
        self.assertIn("From alpha to " + mail.TO_ALL, capture["objective"])
        for team, (message, thread) in copies.items():
            self.assertEqual([(one["message_id"], one["dir"], one["team"]) for one in self.alpha.records(ours, thread)],
                             [(message, "out", team)])
            envelope = self.alpha.envelope(mail.SENT, message)
            self.assertEqual((envelope["to"], envelope["from"], envelope["thread_id"], envelope.get(mail.KIND)),
                             ({"team": team}, {"team": "alpha", "job": ours}, thread, True))
            self.assertIn("delivered message " + message + " to " + team + " in thread " + thread + " (team " + team
                          + " last read never)\n", said)
        self.assertIn("2 delivered, recorded on Job ", said)
        self.assertIn("REPLY NEEDED: a reply from each team is asked", said)
        self.assertEqual(mail.entries(self.alpha.mailbox, mail.NEW), [])
        # THE SAME REQUEST ID AGAIN: nothing new anywhere, and the same receipt.
        self.assertEqual(self.broadcast(request, "--reply-required"), (0, said, None))
        self.assertEqual(self.alpha.mail_jobs(), [ours])
        self.assertEqual(sorted(mail.entries(self.alpha.mailbox, mail.SENT)), sorted(one for one, _ in copies.values()))
        for team in (self.beta, self.gamma):
            self.assertEqual(mail.entries(team.mailbox, mail.NEW), [copies[team.name][0]])
        # The same id with other operands is another request: refused, nothing sent.
        code, _, refusal = self.broadcast(request)
        self.assertIsNone(code)
        self.assertIn(request, str(refusal))
        # `mail list` and `mail show` name the broadcast and each team's delivery.
        listed = self.alpha.mail("list")
        self.assertIn("Broadcasts sent:\n  " + derived(request, "broadcast") + "  New policy  on Job " + ours + "  " + AT
                      + "  REPLY NEEDED  to 2 teams\n", listed)
        for team, (message, _) in copies.items():
            # 0G9: sent, and not received yet: no team has received its copy.
            self.assertIn("\n    " + team + "  " + message + "  sent, not received yet\n", listed + "\n")
        shown = json.loads(self.alpha.mail("show", copies["beta"][0]))
        self.assertEqual(shown["broadcast"]["teams"], [dict(team=team, message_id=copies[team][0], thread_id=copies[team][1],
                                                            state="sent", receipt="not received yet") for team in ("beta", "gamma")])
        self.assertEqual((shown["broadcast"]["request_id"], shown["broadcast"]["job"]), (request, ours))
        # EACH RECEIVER: one message on one conversation Job of its own.
        received = {}
        for team in (self.beta, self.gamma):
            self.assertIn("  recorded  from alpha on new parked Job", team.receive())
            (theirs,) = team.mail_jobs()
            message, thread = copies[team.name]
            self.assertEqual([(one["message_id"], one["dir"], one["team"]) for one in team.records(theirs, thread)],
                             [(message, "in", "alpha")])
            self.assertEqual(self.display(team).mail_of(theirs), dict(total=1, new=1, waiting=0, owed=1))
            received[team.name] = theirs
        # A REPLY FROM BETA lands on alpha's broadcast Job, in beta's thread, and answers beta's copy alone.
        _, reply, _ = self.beta.send("alpha", "Re: New policy", "Done.", "--job", received["beta"], "--reply-to",
                                     copies["beta"][0], at="2026-12-24T11:00:00.000Z")
        self.assertIn(reply + "  recorded  from beta on Job ", self.alpha.receive())
        self.assertEqual(self.alpha.mail_jobs(), [ours])
        self.assertEqual([one["message_id"] for one in self.alpha.records(ours, copies["beta"][1])], [copies["beta"][0], reply])
        self.assertEqual([one["message_id"] for one in self.alpha.records(ours, copies["gamma"][1])], [copies["gamma"][0]])
        self.assertEqual(self.display(self.alpha).mail_of(ours), dict(total=3, new=1, waiting=1, waiting_on={"gamma": 1}))

    def test_a_refusing_mailbox_is_named_with_its_exit_and_every_other_team_is_delivered(self):
        request = str(uuid4())
        new = os.path.join(self.gamma.mailbox, mail.NEW)
        os.chmod(new, 0o755)
        code, said, refusal = self.broadcast(request)
        copies = self.copies(request)
        self.assertIsNone(code)
        self.assertIn("1 of 2 team(s) are not confirmed delivered: team gamma: team gamma's registered mailbox is not usable", str(refusal))
        self.assertIn("delivered message " + copies["beta"][0] + " to beta", said)
        self.assertNotIn(" to gamma ", said)
        self.assertEqual(mail.entries(self.beta.mailbox, mail.NEW), [copies["beta"][0]])
        (exit_one,) = refusal.exits
        self.assertIn("team gamma", exit_one["text"])
        self.assertEqual(exit_one["command"][-2:], ["--request-id", request])
        self.assertIn("--to-all", exit_one["command"])
        self.assertNotIn("--to", exit_one["command"])
        (ours,) = self.alpha.mail_jobs()
        with Authority.open_readonly(self.alpha.store) as authority:
            self.assertEqual([one["thread"] for one in authority.work_discussion(ours)["threads"]],
                             [mail.thread_name(copies["beta"][1])])
        self.assertEqual(mail.entries(self.alpha.mailbox, mail.OUTGOING), [])
        # The record names the whole roster: `mail list` and `mail show` say gamma was not delivered.
        listed = self.alpha.mail("list")
        self.assertIn("  New policy  on Job " + ours + "  " + AT + "  FYI  to 2 teams\n    beta  " + copies["beta"][0]
                      + "  sent, not received yet\n    gamma  " + copies["gamma"][0] + "  not delivered\n", listed)
        shown = json.loads(self.alpha.mail("show", copies["beta"][0]))
        self.assertEqual([(one["team"], one["state"]) for one in shown["broadcast"]["teams"]],
                         [("beta", "sent"), ("gamma", "not delivered")])
        # REPAIRED, THE EXIT DELIVERS TO GAMMA ALONE: beta gets nothing new.
        os.chmod(new, 0o700)
        code, again, refusal = self.broadcast(request)
        self.assertEqual((code, refusal), (0, None), again)
        self.assertIn("delivered message " + copies["gamma"][0] + " to gamma", again)
        self.assertIn("delivered message " + copies["beta"][0] + " to beta", again)
        self.assertEqual(mail.entries(self.beta.mailbox, mail.NEW), [copies["beta"][0]])
        self.assertEqual(mail.entries(self.gamma.mailbox, mail.NEW), [copies["gamma"][0]])
        self.assertEqual(self.alpha.mail_jobs(), [ours])
        self.assertIn("FYI: no reply is asked", again)
        self.assertNotIn(mail.KIND, self.alpha.envelope(mail.SENT, copies["gamma"][0]))
        # A BINDING LOST TO A MOVE (the binding does not travel; the record and the copies do): the exact rerun
        # replays the same receipt and sends nothing new.
        from tools import owner_request
        with mock.patch.object(owner_request, "matched", lambda *args, **kwargs: None):
            self.assertEqual(self.broadcast(request), (0, again, None))
        self.assertEqual(mail.entries(self.beta.mailbox, mail.NEW), [copies["beta"][0]])
        self.assertEqual(self.alpha.mail_jobs(), [ours])

    def test_a_closed_broadcast_job_takes_no_more_copies(self):
        request = str(uuid4())
        new = os.path.join(self.gamma.mailbox, mail.NEW)
        os.chmod(new, 0o755)
        self.broadcast(request)
        os.chmod(new, 0o700)
        copies = self.copies(request)
        row = Authority.project_work
        with mock.patch.object(Authority, "project_work", lambda self, w: dict(row(self, w), status="closed")):
            code, said, refusal = self.broadcast(request)
        self.assertIsNone(code)
        self.assertIn("delivered message " + copies["beta"][0] + " to beta", said)
        self.assertIn("team gamma: the broadcast's Job", str(refusal))
        (alone,) = refusal.exits
        self.assertEqual(alone["label"], "to-gamma")
        self.assertEqual(alone["command"][alone["command"].index("--to") + 1], "gamma")
        self.assertNotIn("--to-all", alone["command"])
        self.assertEqual(alone["fill"], ["<new-uuid>"])
        self.assertEqual((mail.entries(self.alpha.mailbox, mail.OUTGOING), mail.entries(self.gamma.mailbox, mail.NEW)), ([], []))

    def test_a_value_starting_with_a_dash_stays_its_options_value_in_an_exit(self):
        """Review r1 (8): `--subject=-policy`, never `--subject -policy`, which the parser refuses."""
        request = str(uuid4())
        words = mail.send_words("I", to_all=True, subject="-policy", body="-", request_id=request)
        self.assertEqual(words[words.index("--to-all") + 1:], ["--subject=-policy", "--body=-", "--request-id", request])
        parsed = mail_command.parser().parse_args(words[1:])
        self.assertEqual((parsed.subject, parsed.body, parsed.to_all), ("-policy", "-", True))

    def test_a_broadcast_no_team_took_before_a_move_is_delivered_from_its_job_after_it(self):
        """Review r2 (7): every mailbox refused before a move (Job 0DY S5: `instance export`, `instance import`; before
        it `job export`/`job load`); the rerun on the imported instance finds the record's Job (the move keeps its id)
        and captures nothing again."""
        request = str(uuid4())
        for team in (self.beta, self.gamma):
            os.chmod(os.path.join(team.mailbox, mail.NEW), 0o755)
        code, said, refusal = self.broadcast(request)
        self.assertIsNone(code)
        self.assertIn("2 of 2 team(s) are not confirmed delivered", str(refusal))
        (ours,) = self.alpha.mail_jobs()
        moved = self.moved(self.alpha, "alpha-moved")
        self.assertEqual(moved.mail_jobs(), [ours])
        for team in (self.beta, self.gamma):
            os.chmod(os.path.join(team.mailbox, mail.NEW), 0o700)
        code, said, refusal = self.broadcast(request, sender=moved)
        self.assertEqual((code, refusal), (0, None), said)
        self.assertEqual(moved.mail_jobs(), [ours])
        for team, (message, thread) in self.copies(request).items():
            self.assertEqual([one["message_id"] for one in moved.records(ours, thread)], [message])
            self.assertEqual(mail.entries(getattr(self, team).mailbox, mail.NEW), [message])
        self.assertIn(" (" + ours + ") labelled mail, later.", said)

    def test_a_missing_record_under_a_binding_sends_nothing_more(self):
        """Review r2 EDGE (security): a mailbox restored without its record never recomposes the roster."""
        request = str(uuid4())
        self.assertEqual(self.broadcast(request)[0], 0)
        os.unlink(os.path.join(self.alpha.mailbox, mail.BROADCASTS, mail.broadcast_file(derived(request, "broadcast"))))
        self.install("delta-deployment", "delta")
        code, _, refusal = self.broadcast(request)
        self.assertIsNone(code)
        self.assertIn("record of it is missing", str(refusal))
        self.assertEqual([one["label"] for one in refusal.exits], ["list", "again"])
        self.assertEqual(mail.entries(os.path.join(self.config_root, "mail", "mailboxes", "delta"), mail.NEW), [])

    def test_more_teams_than_one_record_names_is_refused_before_anything(self):
        """Copilot ruling 2026-12-27: a roster over the canonical record bound refuses plainly, naming the count, the
        bound and the exit (each team with --to); nothing is kept, captured or sent. The small roster of the other
        cases succeeds."""
        from baton_v12.contracts.canonical import MAX_MEMBERS
        registry = os.path.join(self.config_root, "mail", "registry")
        for number in range(MAX_MEMBERS + 1 - 2):
            team = "extra-" + str(number)
            mail.write_document(os.path.join(registry, team + ".json"), mail.registry_entry(
                team=team, mailbox="/elsewhere/" + team, instance="/elsewhere/" + team + "/instance.json",
                seen_at=AT, team_name=mail_command._team_name))
        code, _, refusal = self.broadcast(str(uuid4()))
        self.assertIsNone(code)
        self.assertIn(str(MAX_MEMBERS + 1) + " other teams are registered", str(refusal))
        self.assertIn("more than the " + str(MAX_MEMBERS), str(refusal))
        to = refusal.exits[0]["command"]
        self.assertEqual((to[to.index("--to") + 1], "--to-all" in to), ("<team>", False))
        self.assertEqual(self.alpha.mail_jobs(), [])
        self.assertFalse(os.path.exists(os.path.join(self.alpha.mailbox, mail.BROADCASTS)))
        self.assertEqual(mail.entries(self.beta.mailbox, mail.NEW), [])

    def test_a_broadcast_continues_nothing_and_needs_another_team(self):
        code, _, refusal = self.broadcast(str(uuid4()), "--job", "X-W1")
        self.assertIsNone(code)
        self.assertIn("drop --job", str(refusal))
        self.assertNotIn("--job", refusal.exits[0]["command"])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            mail_command.parser().parse_args(["send", "--to", "beta", "--to-all", "--subject", "s", "--body", "b",
                                              "--request-id", str(uuid4())])
        for team in ("beta", "gamma"):
            os.unlink(os.path.join(self.config_root, "mail", "registry", team + ".json"))
        code, _, refusal = self.broadcast(str(uuid4()))
        self.assertIsNone(code)
        self.assertIn("no other team is registered", str(refusal))
        self.assertEqual(self.alpha.mail_jobs(), [])


class HeldAndMidTurn(running.Posting, composed_fixture.HandoffJobCase):
    """The receiver is the composed serving deployment and its actual `claude_agent` workload; alpha's real send
    names its Job with `--regarding beta/J`, and the receiver's intake records it there (route "regarding")."""

    def setUp(self):
        super().setUp()
        self.sender, self.alpha = sending_instance(self)
        # Beta's mailbox and registry entry, as its `mail setup` writes them.
        self.box = test_mail_send.MailCase.other_team(self.sender, "beta")

    def arrive(self, authority, subject, body):
        """Alpha sends; beta's intake records it on this deployment's Authority. The message id."""
        _, message_id, _ = self.alpha.send("beta", subject, body, "--regarding", "beta/" + self.work)
        state, said, work = mail_intake.receive(authority, self.owner_of(authority),
                                                dict(team="beta", mailbox=self.box, project=None), message_id)
        self.assertEqual((state, work), ("recorded", self.work), said)
        self.assertIn("which it is regarding (thread opened)", said)
        self.assertEqual(mail.entries(self.box, mail.DONE)[-1:], [message_id])
        return message_id

    def test_a_held_phase_receives_the_message_at_its_next_launch(self):
        held = self.yielded()
        authority = self.authority()
        message_id = self.arrive(authority, "While you wait", "While you wait: the answer may change the schema.")
        self.answered(held)
        self.resumed(held)
        delivered = native_handoffs.delivered_of(held.control, held.resumed)
        self.assertEqual(conversation.message_ids(delivered["conversation"]), [message_id])
        self.assertIsNotNone(delivered.get("continuation"))
        self.assertNotIn("conversation", native_handoffs.delivered_of(held.control, held.attempt_id))
        # The resumed turn's prompt carries the message, as another team's, under the conversation's renderer.
        self.assertEqual(self.turn(held.control, "implementation", held.resumed, held.resumed_roots,
                                   edits={"harness.py": "print('the finished harness')\n"}), 0)
        self.assertIn("While you wait: the answer may change the schema.", self.prompts[-1])
        self.assertIn("NOT owner guidance", self.prompts[-1])
        self.assertIn(conversation.render(delivered["conversation"]), self.prompts[-1])

    def test_a_message_arriving_mid_turn_continues_the_same_session_with_it_inline(self):
        import claude_agent
        authority = self.authority()
        held = self.started()
        self.assertNotIn("conversation", native_handoffs.delivered_of(held.control, held.attempt_id))
        original, calls, arrived = self.provider, [], []

        def provider(*args, **kwargs):
            invoke = original(*args, **kwargs)

            def run(argv, **options):
                done = invoke(argv, **options)
                if argv[0] == claude_agent.PROVIDER_PROGRAM:
                    calls.append(list(argv))
                    # The provider's result record names its session, as a real one does (the seam writes none).
                    os.write(options["stdout"], json.dumps(dict(type="result", subtype="success", is_error=False,
                                                                session_id="session-mail")).encode())
                    if not arrived:
                        # THE MESSAGE ARRIVES WHILE THE TURN RUNS, after the provider wrote its response (so the turn
                        # did not account for it): alpha sends, beta records it, the manager's inbox tick publishes
                        # it into this attempt's exchange.
                        arrived.append(self.arrive(authority, "Mid-turn", "Mid-turn: also log the totals."))
                        held.composed._inbox_tick()
                return done
            return run
        with mock.patch.object(self, "provider", provider):
            self.assertEqual(self.turn(held.control, "implementation", held.attempt_id, held.roots,
                                       edits={"harness.py": "print('mail delivered')\n"}), 0)
        self.assertEqual(len(calls), 2, calls)
        self.assertNotIn("Mid-turn: also log the totals.", calls[0][-1])
        # The harness catch-up resumes THE SAME SESSION with the message inline.
        self.assertEqual(calls[1][calls[1].index("--resume") + 1], "session-mail")
        self.assertIn("Mid-turn: also log the totals.", calls[1][-1])
        self.assertIn(arrived[0], calls[1][-1])
        # 0C1: the catch-up carries the message with its head, opening with its kind (`mail.presented`).
        self.assertIn(json.dumps("\nFYI\nSubject: Mid-turn\n")[1:-1], calls[1][-1])


class UrgentReplacement(running.Posting, unittest.TestCase):
    """Plan 3.4 "Urgent" over the installed, serving receiver: the owner cancels the running Run and replaces it, and
    the replacement's first attempt is delivered the message at launch."""

    installed = running.EveryOfferedExitRuns.installed
    run_exit = running.EveryOfferedExitRuns.run_exit
    status = running.EveryOfferedExitRuns.status

    def test_an_urgent_message_is_delivered_by_cancel_then_replace_run(self):
        from baton_v12.job_manager import job_words
        case, held = self.installed()
        # Alpha's instance is installed after the receiver, so both teams' `mail` commands share its HOME.
        _, alpha = sending_instance(self)
        run_mail(case.selector, "setup", "--team", "beta", "--project", case.creation_project)
        started = case.driven(held, case.job)
        self.assertNotIn("conversation", native_handoffs.delivered_of(held["control"], started["attempt_id"]))
        # THE URGENT MESSAGE, about the running Job, arrives on its Job through beta's serving intake (it reads nothing).
        _, urgent, _ = alpha.send("beta", "Stop: wrong API", "Urgent: the v1 API is withdrawn; use v2.",
                                  "--regarding", "beta/" + self.work)
        said = test_mail_intake.manager_receive(case.selector, AT)
        self.assertIn(urgent + "  recorded  from alpha on Job ", said)
        self.assertIn("which it is regarding (thread opened)", said)
        thread = alpha.envelope(mail.SENT, urgent)["thread_id"]
        with Authority.open_readonly(case.owned["authority_store"]) as authority:
            self.assertEqual(authority.work_of_thread(mail.thread_name(thread)), [self.work])
        # THE OWNER CANCELS THE RUNNING RUN, then replaces it.
        self.run_exit(dict(command=["baton"] + job_words.cancel_run(self.work, case.job, case.selector,
                                                                    reason="<reason>")))
        case.ticked(held, rounds=3)
        successor = json.loads(self.run_exit(mail_delivery.replace_exit(case.job, self.work, case.selector)))["run_id"]
        self.assertNotEqual(successor, case.job)
        new = case.driven(held, successor)
        delivered = native_handoffs.delivered_of(held["control"], new["attempt_id"])
        self.assertEqual(conversation.message_ids(delivered["conversation"]), [urgent])
        [threaded] = delivered["conversation"]["threads"]
        self.assertEqual(threaded["team"], "alpha")
        self.assertIn("Urgent: the v1 API is withdrawn; use v2.", conversation.render(delivered["conversation"]))
        # M4 DISPLAY over the serving receiver: the message is new for us on the Job of the replacement Run, whose
        # Messages tab says its first attempt got it at launch.
        seen = Display(self, case.selector)
        self.assertEqual(seen.member, member("beta", for_us=1, jobs=1))
        self.assertEqual(seen.line(), "team beta; 1 for us in 1 Job; 0 waiting for other teams")
        self.assertEqual((seen.mail_of(self.work), seen.rows()["B"]), (dict(total=1, new=1, waiting=0), "1/1"))
        self.assertEqual(seen.for_us(), ["B"])
        shown = seen.messages("B")
        self.assertIn("[1 Phases][2 Messages 1/1]", shown)
        self.assertEqual(sum("from alpha to beta · mail" in line and "Message " + urgent + " · thread " + thread in line
                             and "Mark: new · fyi · delivered to 1" in line for line in shown), 1, shown)
        # The cancelled Run owes no mail: its message was delivered by its replacement.
        run, actions = self.status(case.job)
        self.assertNotIn("mail", run)
        self.assertEqual([one for one in actions if one["phase"] == "mail"], [])


if __name__ == "__main__":
    unittest.main()
