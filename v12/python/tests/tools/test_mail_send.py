"""092 M1: `mail setup|send|list|show` and the manager's serve-start registration.

One really installed fixture instance (`test_connected_creation`), its real Authority and owner authentication. The
receiving team is a registry entry and a mailbox under this case's own root: no second instance, no live mail between
instances, no provider, engine or Docker. HOME and XDG_CONFIG_HOME are this case's own temporary directories, so the
default registry and mailboxes are too.
"""
import contextlib
import gc
import io
import json
import os
import stat
import sys
import types
import unittest
import warnings
from pathlib import Path
from unittest import mock
from uuid import uuid4

from baton_v12 import mail
from baton_v12.authority import Authority
from baton_v12.authority.identity import derived
from tools import instance, mail_command, stack_command
from tests.tools import test_connected_creation


def run_mail(selector, *argv, at="2026-12-23T10:00:00.000Z"):
    """One `mail` command on the instance SELECTOR, as the installed dispatcher runs it, at AT (an instant or a clock);
    its output. A non-zero exit fails the case."""
    out = io.StringIO()
    code = mail_command.main([argv[0], "--instance", selector, *argv[1:]], stream=out,
                             clock=at if callable(at) else (lambda: at))
    if code != 0:
        raise AssertionError("mail " + " ".join(argv) + " exited " + str(code) + "\n" + out.getvalue())
    return out.getvalue()


def clock(*instants):
    held = list(instants)
    return lambda: held.pop(0) if len(held) > 1 else held[0]


# Job 0K3: the members 12.14.14's `check_registry` accepts, frozen as that release shipped them (exactly these, no
# other): every release on a host reads the shared registry, so every entry this release writes must pass it.
RELEASE_12_14_14_REGISTRY = {"schema", "team", "mailbox", "reads", "instance", "seen_at"}


def assert_12_14_14_reads(case, place):
    """Job 0K3: that 12.14.14 accepts the registry entry at `place` (`RELEASE_12_14_14_REGISTRY`, its schema too)."""
    document = json.loads(Path(place).read_bytes())
    case.assertEqual((set(document), document["schema"]), (RELEASE_12_14_14_REGISTRY, "baton.mail-registry/1"), place)


class MailCase(test_connected_creation.ConnectedCreationCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.realpath(os.path.join(self.root, "home"))
        os.makedirs(os.path.join(self.home, "xdg"), mode=0o700)
        environ = mock.patch.dict(os.environ, {"HOME": self.home, "XDG_CONFIG_HOME": os.path.join(self.home, "xdg")})
        environ.start()
        self.addCleanup(environ.stop)
        self.installed(jobs=[], line_declared_base="a" * 40, canonical_target_id="target-1")
        self.selector = instance.layout(self.state)["instance"]
        self.config_root = os.path.join(self.home, "xdg", "baton")
        # 0G9: the fixture world has every team's manager serving (receiving); no stack runs here, so the one read of it
        # (`mail_command.manager_stopped`) answers "running" until a case sets `managers_serve` False, which reads the
        # real process records (`stack.manager_stopped`).
        self.managers_serve = True
        real = mail_command.manager_stopped
        serving = mock.patch.object(mail_command, "manager_stopped",
                                    side_effect=lambda destination: False if self.managers_serve else real(destination))
        serving.start()
        self.addCleanup(serving.stop)

    def run_mail(self, *argv, at="2026-12-23T10:00:00.000Z"):
        return run_mail(self.selector, *argv, at=at)

    def refused(self, *argv, at="2026-12-23T10:00:00.000Z"):
        with self.assertRaises(Exception) as raised:
            self.run_mail(*argv, at=at)
        return raised.exception

    def set_up(self, team="ours"):
        return self.run_mail("setup", "--team", team, "--project", self.creation_project)

    def other_team(self, team="other", last_read=None):
        """A registered receiving team: its private mailbox and its registry entry, as its own `mail setup` writes (0F8:
        and its reads, `last_read`)."""
        box = mail.make_mailbox(os.path.join(self.config_root, "mail", "mailboxes", team))
        mail.make_private(os.path.join(self.config_root, "mail", "registry"))
        mail.write_document(os.path.join(self.config_root, "mail", "registry", team + ".json"),
                            mail.registry_entry(team=team, mailbox=box, instance="/elsewhere/" + team + "/instance.json",
                                                seen_at="2026-12-23T09:00:00.000Z", team_name=mail_command._team_name))
        if last_read is not None:
            mail.record_last_read(box, last_read)
        return box

    @staticmethod
    def stopped_before_recording():
        """The send stops after binding its intent and persisting outgoing/, before its recording transaction."""
        from tools import owner_request
        bound = owner_request.bound

        def stopped(*args, **kwargs):
            if kwargs.get("act") is not None:
                raise OSError("stopped")
            return bound(*args, **kwargs)
        return mock.patch.object(owner_request, "bound", stopped)

    def mine(self):
        return os.path.join(self.config_root, "mail", "mailboxes", "ours")

    def send(self, *argv, request=None, at="2026-12-23T10:00:00.000Z"):
        request = request or str(uuid4())
        return request, self.run_mail("send", "--to", "other", "--subject", "Export format", *argv,
                                      "--request-id", request, at=at)

    def discussion(self, work):
        with Authority.open_readonly(self.owned["authority_store"]) as authority:
            return authority.work_discussion(work), authority.work_capture(work), authority.project_work(work)

    @staticmethod
    def file(*parts):
        return mail.read_file(os.path.join(*parts), mail.MAX_ENVELOPE_BYTES)


class Setup(MailCase):
    def test_setup_writes_the_configuration_the_registry_entry_and_a_private_mailbox(self):
        said = self.set_up()
        self.assertIn("mail is set up for team ours (configured)", said)
        config = json.loads(Path(self.state, "config", "mail.json").read_bytes())
        self.assertEqual(config, {"schema": "baton.mail-config/1", "team": "ours", "project": self.creation_project,
                                  "mailbox": self.mine(), "registry": os.path.join(self.config_root, "mail", "registry")})
        self.assertEqual(stat.S_IMODE(os.stat(Path(self.state, "config", "mail.json")).st_mode), 0o600)
        for name in ("",) + mail.DIRECTORIES:
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.mine(), name)).st_mode), 0o700, name)
        entry = json.loads(Path(config["registry"], "ours.json").read_bytes())
        self.assertEqual(entry, {"schema": "baton.mail-registry/1", "team": "ours", "mailbox": self.mine(),
                                 "reads": ["baton.mail/1", "baton.mail/1+reply_required"], "instance": self.selector,
                                 "seen_at": "2026-12-23T10:00:00.000Z"})
        self.assertIn("mail is set up for team ours (unchanged)", self.set_up())

    def test_setup_names_the_team_once_and_keeps_one_mailbox_per_team(self):
        refusal = self.refused("setup", "--project", self.creation_project)
        self.assertIn("installed without a team name", str(refusal))
        self.assertIn("--team", refusal.exits[0]["command"])
        self.assertEqual(refusal.exits[0]["fill"], ["<team>"])
        self.assertFalse(Path(self.state, "config", "mail.json").exists())
        elsewhere = self.other_team("ours")
        refusal = self.refused("setup", "--team", "ours", "--project", self.creation_project, "--mailbox",
                               os.path.join(self.root, "another-box"))
        self.assertIn("team ours is registered with the mailbox " + elsewhere, str(refusal))
        self.assertEqual(refusal.exits[0]["command"][-2:], ["--mailbox", elsewhere])
        self.assertFalse(Path(self.state, "config", "mail.json").exists())
        self.assertIn("(configured)", self.run_mail("setup", "--team", "ours", "--project", self.creation_project,
                                                    "--mailbox", elsewhere))

    def test_an_instance_that_does_not_own_its_team_sets_up_nothing(self):
        """Review r2 EDGE 1: a retired instance (or one awaiting its load) is refused before any directory or file."""
        with mock.patch.object(instance, "team_notice", lambda document: "retired: the team name ours names X"):
            refusal = self.refused("setup", "--team", "ours", "--project", self.creation_project)
        self.assertIn("does not own team", str(refusal))
        self.assertEqual(refusal.exits[0]["command"][-3:], ["setup", "--instance", mail_command.owning_instance(
            instance.read(self.selector))])
        self.assertFalse(Path(self.state, "config", "mail.json").exists())
        self.assertFalse(os.path.exists(os.path.join(self.config_root, "mail")))

    def test_the_registry_names_the_team_link_of_an_instance_installed_with_a_team(self):
        self.assertEqual(mail_command.owning_instance({"destination": "/i/projects/baton-1/instance", "team": "baton"}),
                         "/i/projects/baton/instance/instance.json")
        self.assertEqual(mail_command.owning_instance({"destination": "/i/projects/baton-1/instance"}),
                         "/i/projects/baton-1/instance/instance.json")

    def test_mail_is_dispatched_by_the_installed_command(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(stack_command.cli(["mail", "--help"]), 0)
        for verb in mail_command.VERBS:
            self.assertIn(verb, out.getvalue())
        out, err = io.StringIO(), io.StringIO()
        # A refused `mail send`/`mail setup` leaks the Authority it opened (`mail_command.py` cmd_send, cmd_setup:
        # reported in 0AA r2). Its ResourceWarning, or an earlier case's collected meanwhile, is captured apart, so
        # stderr is the refusal alone and starts with it.
        gc.collect()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = stack_command.cli(["mail", "send", "--instance", self.selector, "--to", "other", "--subject",
                                          "S", "--body", "b", "--request-id", str(uuid4())])
                gc.collect()
        self.assertEqual([one.category for one in caught if one.category is not ResourceWarning], [])
        self.assertEqual(code, 2, err.getvalue())
        self.assertTrue(err.getvalue().startswith("refused: mail is not set up for this instance"), err.getvalue())
        self.assertIn("mail setup --instance " + self.selector, err.getvalue())


class Send(MailCase):
    def setUp(self):
        super().setUp()
        self.set_up()
        self.box = self.other_team()

    def test_a_send_without_a_job_captures_a_parked_mail_later_job_and_publishes_once(self):
        request, said = self.send("--body", "Which version reads the export?")
        message_id = derived(request, "mail")
        published = self.file(self.box, "new", message_id + ".json")
        self.assertEqual(published, self.file(self.mine(), "sent", message_id + ".json"), "the same bytes")
        self.assertEqual(mail.entries(self.mine(), "outgoing"), [])
        envelope = mail.parse_envelope(published, mail_command._team_name)
        work = envelope["from"]["job"]
        self.assertEqual((envelope["from"]["team"], envelope["to"], envelope["thread_id"], envelope["in_reply_to"]),
                         ("ours", {"team": "other"}, derived(request, "thread"), []))
        held, capture, row = self.discussion(work)
        self.assertEqual((capture["display_name"], capture["labels"], row["phase"]), ("Export format", ["later", "mail"],
                                                                                     "parked"))
        self.assertEqual(capture["objective"], "Subject: Export format\nFrom ours to other\n\nWhich version reads the export?")
        name = "mail-" + envelope["thread_id"]
        self.assertEqual([one["thread"] for one in held["threads"]], [name])
        self.assertEqual(len(held["posts"]), 1)
        record = mail.post_record(name, held["posts"][0]["body"])
        self.assertEqual((record["dir"], record["team"], record["message_id"]), ("out", "other", message_id))
        self.assertIn("sent message " + message_id + " to other", said)
        self.assertIn("new parked Job", said)
        # THE SAME REQUEST AGAIN replays: nothing is captured, posted or published twice.
        _, again = self.send("--body", "Which version reads the export?", request=request)
        self.assertIn("already sent message " + message_id, again)
        self.assertEqual(len(self.discussion(work)[0]["posts"]), 1)
        self.assertEqual(os.listdir(os.path.join(self.box, "new")), [message_id + ".json"])

    def test_a_send_with_its_job_continues_that_jobs_thread_and_answers_its_messages(self):
        first, _ = self.send("--body", "Question one")
        work = mail.parse_envelope(self.file(self.box, "new", derived(first, "mail") + ".json"),
                                   mail_command._team_name)["from"]["job"]
        second, said = self.send("--body", "Question two", "--job", work, "--reply-to", derived(first, "mail"))
        envelope = mail.parse_envelope(self.file(self.box, "new", derived(second, "mail") + ".json"),
                                       mail_command._team_name)
        self.assertEqual((envelope["thread_id"], envelope["in_reply_to"], envelope["from"]["job"]),
                         (derived(first, "thread"), [derived(first, "mail")], work))
        self.assertIn("recorded on Job", said)
        held = self.discussion(work)[0]
        self.assertEqual(len(held["threads"]), 1)
        self.assertEqual([mail.post_record(one["thread"], one["body"])["message_id"] for one in held["posts"]],
                         [derived(first, "mail"), derived(second, "mail")])
        unknown = str(uuid4())
        refusal = self.refused("send", "--to", "other", "--subject", "S", "--body", "b", "--job", work, "--reply-to",
                               unknown, "--request-id", str(uuid4()))
        self.assertIn("holds no message " + unknown, str(refusal))
        refusal = self.refused("send", "--to", "other", "--subject", "S", "--body", "b", "--thread", str(uuid4()),
                               "--request-id", str(uuid4()))
        self.assertIn("name the Job holding it with --job", str(refusal))
        self.assertEqual(refusal.exits[0]["fill"], ["<job>"])
        # Plan 2.2 (review r1 EDGE): with neither --reply-to nor --thread the message starts a new thread on the Job.
        third, _ = self.send("--body", "A new topic", "--job", work)
        self.assertEqual(sorted(one["thread"] for one in self.discussion(work)[0]["threads"]),
                         sorted(["mail-" + derived(first, "thread"), "mail-" + derived(third, "thread")]))

    def test_an_interrupted_send_republishes_identical_bytes(self):
        # (a) Stopped after persisting, before recording: the rerun, an hour later, sends the persisted message.
        request = str(uuid4())
        message_id = derived(request, "mail")
        with self.stopped_before_recording():
            with self.assertRaises(OSError):
                self.send("--body", "Persisted first", request=request, at="2026-12-23T10:00:00.000Z")
        kept = self.file(self.mine(), "outgoing", message_id + ".json")
        self.assertIsNotNone(kept)
        self.assertEqual(os.listdir(os.path.join(self.box, "new")), [])
        # Review r2 EDGE 3: the rerun captures in the project bound with the intent; it selects none again.
        from tools import job_capture_command
        with mock.patch.object(job_capture_command, "select_project", side_effect=AssertionError("reselected")):
            self.send("--body", "Persisted first", request=request, at="2026-12-23T11:00:00.000Z")
        self.assertEqual(self.file(self.box, "new", message_id + ".json"), kept)
        self.assertEqual(mail.parse_envelope(kept, mail_command._team_name)["created_at"], "2026-12-23T10:00:00.000Z")
        work = mail.parse_envelope(kept, mail_command._team_name)["from"]["job"]
        self.assertEqual(len(self.discussion(work)[0]["posts"]), 1)
        # (b) Stopped after recording, before publication: "publication not confirmed", and the rerun publishes the
        # recorded bytes.
        request = str(uuid4())
        message_id = derived(request, "mail")
        with mock.patch.object(mail, "publish", side_effect=OSError(28, "No space left on device")):
            refusal = self.refused("send", "--to", "other", "--subject", "Export format", "--body", "Recorded first",
                                   "--job", work, "--request-id", request, at="2026-12-23T12:00:00.000Z")
        self.assertIn("publication not confirmed", str(refusal))
        self.assertIn("is recorded on Job", str(refusal))
        self.assertEqual(refusal.exits[0]["command"][-1], request)
        kept = self.file(self.mine(), "outgoing", message_id + ".json")
        # Review r3 EDGE (092 M2): a retry failing to persist says what is recorded, read from the Job's posts.
        with mock.patch.object(mail, "persist_outgoing", side_effect=OSError(5, "Input/output error")):
            refusal = self.refused("send", "--to", "other", "--subject", "Export format", "--body", "Recorded first",
                                   "--job", work, "--request-id", request, at="2026-12-23T12:30:00.000Z")
        self.assertIn("is bound to this message; it is recorded on Job", str(refusal))
        self.assertIn("its publication is not confirmed", str(refusal))
        listed = self.run_mail("list")
        self.assertIn(message_id + "  publication not confirmed  to other", listed)
        shown = json.loads(self.run_mail("show", message_id))
        self.assertEqual((shown["state"], shown["envelope"]["body"]), ("publication not confirmed", "Recorded first"))
        self.send("--body", "Recorded first", "--job", work, request=request, at="2026-12-23T13:00:00.000Z")
        self.assertEqual(self.file(self.box, "new", message_id + ".json"), kept)
        self.assertEqual(len(self.discussion(work)[0]["posts"]), 2)
        # 0G9: "sent" is published; the other team has not received it yet (its new/ still holds it).
        self.assertIn(message_id + "  sent, not received yet  to other", self.run_mail("list"))

    def test_a_retry_is_the_complete_original_request(self):
        """Review r1 #9: an interrupted answer retried without its --reply-to is refused by the request rule; it never
        publishes the earlier answer under changed arguments."""
        first, _ = self.send("--body", "Question")
        work = mail.parse_envelope(self.file(self.box, "new", derived(first, "mail") + ".json"),
                                   mail_command._team_name)["from"]["job"]
        request = str(uuid4())
        with mock.patch.object(mail, "persist_outgoing", side_effect=OSError(5, "Input/output error")):
            refusal = self.refused("send", "--to", "other", "--subject", "Export format", "--body", "Answer", "--job",
                                   work, "--reply-to", derived(first, "mail"), "--request-id", request)
        # Review r2 EDGE 2: the request is bound by now, and the refusal says so.
        self.assertIn("Request " + request + " is bound to this message; nothing was recorded or published",
                      str(refusal))
        refusal = self.refused("send", "--to", "other", "--subject", "Export format", "--body", "Answer", "--job", work,
                               "--request-id", request)
        self.assertIn("with other arguments: --reply-to", str(refusal))
        self.assertEqual(os.listdir(os.path.join(self.box, "new")), [derived(first, "mail") + ".json"])
        self.send("--body", "Answer", "--job", work, "--reply-to", derived(first, "mail"), request=request)
        self.assertEqual(mail.parse_envelope(self.file(self.box, "new", derived(request, "mail") + ".json"),
                                             mail_command._team_name)["in_reply_to"], [derived(first, "mail")])

    def test_a_job_closed_before_the_post_takes_nothing(self):
        """Review r1 EDGE: the recording transaction proves the named Job still open."""
        first, _ = self.send("--body", "Question")
        work = mail.parse_envelope(self.file(self.box, "new", derived(first, "mail") + ".json"),
                                   mail_command._team_name)["from"]["job"]
        request = str(uuid4())
        with self.stopped_before_recording():
            self.refused("send", "--to", "other", "--subject", "Export format", "--body", "Late", "--job", work,
                         "--request-id", request)
        self.assertEqual(mail.entries(self.mine(), "outgoing"), [derived(request, "mail")])
        row = Authority.project_work
        with mock.patch.object(Authority, "project_work", lambda self, w: dict(row(self, w), status="closed")):
            refusal = self.refused("send", "--to", "other", "--subject", "Export format", "--body", "Late", "--job",
                                   work, "--request-id", request)
        self.assertIn("closed before this message was recorded", str(refusal))
        self.assertEqual(refusal.exits[0]["fill"], ["<new-uuid>"])
        self.assertEqual(mail.entries(self.mine(), "outgoing"), [])
        self.assertEqual(len(self.discussion(work)[0]["posts"]), 1)
        self.assertEqual(os.listdir(os.path.join(self.box, "new")), [derived(first, "mail") + ".json"])

    def test_an_instance_that_does_not_own_its_team_uses_no_mail(self):
        """Review r1 EDGE: a retired instance (or one awaiting its load) neither reads nor writes the team's mail."""
        with mock.patch.object(instance, "team_notice", lambda document: "retired: the team name ours names X"):
            for argv in (("list",), ("send", "--to", "other", "--subject", "S", "--body", "b", "--request-id",
                                     str(uuid4()))):
                with self.subTest(argv=argv[0]):
                    refusal = self.refused(*argv)
                    self.assertIn("does not own team", str(refusal))
                    self.assertEqual(refusal.exits[0]["command"][-1], mail_command.owning_instance(
                        instance.read(self.selector)))
        self.assertEqual(mail.entries(self.mine(), "outgoing"), [])

    def test_an_already_published_message_moves_to_sent(self):
        request = str(uuid4())
        message_id = derived(request, "mail")
        with mock.patch.object(mail, "settle_sent", side_effect=OSError(5, "Input/output error")):
            self.refused("send", "--to", "other", "--subject", "Export format", "--body", "Once", "--request-id", request)
        published = os.path.join(self.box, "new", message_id + ".json")
        before = os.stat(published)
        self.assertEqual(mail.entries(self.mine(), "outgoing"), [message_id])
        _, said = self.send("--body", "Once", request=request)
        self.assertIn("already sent message " + message_id, said)
        self.assertEqual(os.stat(published).st_ino, before.st_ino, "the receiver's file is never replaced")
        self.assertEqual((mail.entries(self.mine(), "outgoing"), mail.entries(self.mine(), "sent")), ([], [message_id]))

    def test_one_request_id_names_one_message(self):
        request, _ = self.send("--body", "First")
        refusal = self.refused("send", "--to", "other", "--subject", "Another subject", "--body", "First",
                               "--request-id", request)
        self.assertIn("is already bound to `mail send` with other arguments: --subject", str(refusal))
        refusal = self.refused("send", "--to", "other", "--subject", "Export format", "--body", "Other text",
                               "--request-id", request)
        self.assertIn("--body-file/--body", str(refusal))
        self.assertEqual(len(os.listdir(os.path.join(self.box, "new"))), 1)

    def test_refusals_before_anything_is_written_name_their_fix(self):
        refusal = self.refused("send", "--to", "nobody", "--subject", "S", "--body", "b", "--request-id", str(uuid4()))
        self.assertIn("no team 'nobody' is registered", str(refusal))
        self.assertIn("registered: other, ours", str(refusal))
        self.assertEqual([one["command"][one["command"].index("--to") + 1] for one in refusal.exits[:2]],
                         ["other", "ours"])
        refusal = self.refused("send", "--to", "other", "--subject", "S", "--body", "x" * 14801,
                               "--request-id", str(uuid4()))
        self.assertIn("the body is 14801 bytes of UTF-8 and a message carries at most 14800: send it as several "
                      "messages in the same thread", str(refusal), "the one body limit of mail.check_body (review r2 K)")
        self.assertEqual(refusal.exits[0]["fill"], ["<first-part>", "<new-uuid>"])
        # Review r1 C-e: the byte limit is checked before decoding, so a long valid body read from standard input
        # (cut by the bounded read mid-character) gets the split advice, never an encoding refusal.
        with mock.patch.object(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(("€" * 20000).encode()))):
            refusal = self.refused("send", "--to", "other", "--subject", "S", "--body", "-", "--request-id",
                                   str(uuid4()))
        self.assertIn("the body is over 14800 bytes of UTF-8 and a message carries at most 14800: send it as several "
                      "messages in the same thread", str(refusal))
        self.assertEqual(refusal.exits[0]["fill"], ["<first-part>", "<new-uuid>"])
        # Review r1 EDGE: an operand refusal leaves that operand to fill, never "run as shown".
        refusal = self.refused("send", "--to", "other", "--subject", "S", "--body", "b", "--job", "J",
                               *[word for one in range(17) for word in ("--reply-to", str(uuid4()))],
                               "--request-id", str(uuid4()))
        self.assertIn("at most 16 messages", str(refusal))
        self.assertEqual(refusal.exits[0]["fill"], ["<message>"])
        os.chmod(os.path.join(self.box, "new"), 0o777)
        self.addCleanup(os.chmod, os.path.join(self.box, "new"), 0o700)
        refusal = self.refused("send", "--to", "other", "--subject", "S", "--body", "b", "--request-id", str(uuid4()))
        self.assertIn("other's registered mailbox is not usable", str(refusal))
        self.assertEqual((mail.entries(self.mine(), "outgoing"), mail.entries(self.mine(), "sent")), ([], []))
        with Authority.open_readonly(self.owned["authority_store"]) as authority:
            self.assertEqual([one for one in authority.works_with_labels(all_of=("mail",))], [])


class TheKindChosenBySender(MailCase):
    """0C1 (owner 2026-12-25): `mail send` is FYI unless `--reply-required` asks for a reply."""

    def setUp(self):
        MailCase.setUp(self)
        self.set_up()
        self.box = self.other_team()

    def test_reply_required_is_carried_in_the_envelope_and_the_record_and_said(self):
        request, said = self.send("--body", "Which version?", "--reply-required")
        message_id = derived(request, "mail")
        envelope = mail.parse_envelope(self.file(self.box, "new", message_id + ".json"), mail_command._team_name)
        self.assertIs(envelope["reply_required"], True)
        held = self.discussion(envelope["from"]["job"])[0]
        record = mail.post_record(held["posts"][0]["thread"], held["posts"][0]["body"])
        self.assertIs(record["reply_required"], True)
        self.assertIn("REPLY NEEDED: a reply from team other is asked", said)
        # The same request without the flag is another request: refused, naming the operand.
        refusal = self.refused("send", "--to", "other", "--subject", "Export format", "--body", "Which version?",
                               "--request-id", request)
        self.assertIn("--reply-required", str(refusal))
        # Review r1: adding the flag to an FYI's id names the flag, never "another owner".
        request, said = self.send("--body", "A tip")
        refusal = self.refused("send", "--to", "other", "--subject", "Export format", "--body", "A tip", "--reply-required",
                               "--request-id", request)
        self.assertIn("--reply-required (not named when recorded, this command names it)", str(refusal))
        self.assertNotIn("another owner", str(refusal))
        self.assertNotIn("reply_required", mail.parse_envelope(self.file(self.box, "new", derived(request, "mail") + ".json"),
                                                               mail_command._team_name))
        self.assertIn("FYI: no reply is asked", said)

    def test_a_closing_message_asks_nothing_and_an_older_receiver_gets_fyi_only(self):
        refusal = self.refused("send", "--to", "other", "--subject", "S", "--body", "b", "--closes", "--reply-required",
                               "--request-id", str(uuid4()))
        self.assertIn("a message that closes its thread asks nothing", str(refusal))
        self.assertEqual([("--closes" in one["command"], "--reply-required" in one["command"]) for one in refusal.exits],
                         [(True, False), (False, True)])
        # A receiver whose instance reads no kind (an older release): a reply-required send is refused with the FYI
        # send as its exit, and an FYI still goes.
        place = os.path.join(self.config_root, "mail", "registry", "other.json")
        entry = mail.loads(mail.read_file(place), place)
        mail.write_document(place, dict(entry, reads=["baton.mail/1"]))
        refusal = self.refused("send", "--to", "other", "--subject", "S", "--body", "b", "--reply-required",
                               "--request-id", str(uuid4()))
        self.assertIn("not reply-required mail (baton.mail/1+reply_required); send it as FYI", str(refusal))
        self.assertNotIn("--reply-required", refusal.exits[0]["command"])
        self.assertEqual((mail.entries(self.mine(), "outgoing"), mail.entries(self.mine(), "sent")), ([], []))
        self.send("--body", "b")
        self.assertEqual(len(os.listdir(os.path.join(self.box, "new"))), 1)


class ServingRegistration(MailCase):
    def test_an_idle_team_is_registered_when_its_manager_starts_serving(self):
        deployment = instance.layout(self.state)["deployment"]
        self.assertIsNone(mail_command.serving_registration(deployment, clock=lambda: "2026-12-23T08:00:00.000Z"),
                          "no mail set up: nothing is written")
        self.assertFalse(os.path.exists(os.path.join(self.config_root, "mail")))
        self.set_up()
        entry = os.path.join(self.config_root, "mail", "registry", "ours.json")
        # No Job, no message: an idle team is registered all the same, seen now (RULE 3: its entry names it).
        written = mail_command.serving_registration(deployment, clock=lambda: "2026-12-24T08:00:00.000Z")
        self.assertEqual(json.loads(Path(entry).read_bytes()), written)
        self.assertEqual((written["seen_at"], written["mailbox"]), ("2026-12-24T08:00:00.000Z", self.mine()))
        with mock.patch.dict(os.environ, {"BATON_V12_STAGE_EXECUTION_CONFIG": deployment}):
            self.assertEqual(mail_command.serving_registration(clock=lambda: "2026-12-25T08:00:00.000Z")["seen_at"],
                             "2026-12-25T08:00:00.000Z")
        os.unlink(entry)
        mail.write_document(entry, dict(written, mailbox="/another/box"))
        said = io.StringIO()
        self.assertIsNone(mail_command.serving_registration(deployment, clock=lambda: "x", stream=said))
        self.assertIn("mail registration refused: team ours is registered with the mailbox /another/box", said.getvalue())
        self.assertIn("mail setup --instance " + self.selector + " --team ours --project " + self.creation_project,
                      said.getvalue())

    def test_the_serving_manager_registers_before_it_serves(self):
        from tools import credential_sweep, job_manager
        calls = []

        @contextlib.contextmanager
        def held(*args, **kwargs):
            yield object()
        taken = types.SimpleNamespace(control="control", incarnation="i-1", operations="x:y", once=True, interval=1)  # 0G3: the image recheck reads the interval before the loop
        with mock.patch.object(job_manager, "_stack_sampler"), mock.patch.object(job_manager, "_job_store", held), \
                mock.patch.object(job_manager.ControlStore, "open", held), \
                mock.patch.object(job_manager, "_operations_from", lambda *a: types.SimpleNamespace(configuration={})), \
                mock.patch.object(credential_sweep, "serving_sweep"), mock.patch("signal.signal"), \
                mock.patch.object(job_manager, "reconcile", lambda *a, **k: calls.append("reconcile") or {}), \
                mock.patch.object(job_manager, "_emit", lambda *a: 0), \
                mock.patch.object(mail_command, "serving_registration", lambda: calls.append("registered")), \
                contextlib.redirect_stderr(io.StringIO()):
            job_manager._serve(taken, lambda: "2026-12-23T10:00:00.000Z", io.StringIO())
        self.assertEqual(calls, ["registered", "reconcile"])


class ReceiptAndAway(MailCase):
    """0G9 (owner 2026-12-27): the sender tells "sent" from "received by the recipient", its status names a
    reply-required message not received after `mail.UNRECEIVED_SECONDS` (at once while the team is AWAY), and a team
    whose manager is not running, or that declared itself away, shows AWAY at `mail send` and in `mail list`."""

    def setUp(self):
        MailCase.setUp(self)
        self.set_up()
        self.box = self.other_team()

    def member(self, now=None):
        import time
        return mail_command.mailbox_state(instance.read(self.selector)["destination"], now=now or time.time())

    def printed(self, member):
        from tools import stack
        out = io.StringIO()
        stack._print_mail(member, out)
        return out.getvalue()

    def test_a_reply_required_message_is_sent_then_received_and_named_while_it_is_not(self):
        import time
        request, said = self.send("--body", "Which version?", "--reply-required")
        message_id = derived(request, "mail")
        self.send("--body", "A tip")                                      # an FYI is never named
        self.assertNotIn("AWAY", said)
        self.assertIn("  " + message_id + "  sent, not received yet  to other", self.run_mail("list"))
        self.assertEqual(json.loads(self.run_mail("show", message_id))["receipt"], "not received yet")
        # Just published: not named yet. Past the bound, the reply-required one alone is.
        self.assertNotIn("unreceived", self.member())
        late = self.member(time.time() + mail.UNRECEIVED_SECONDS + 1)["unreceived"]
        self.assertEqual(late, [dict(message_id=message_id, team="other", subject="Export format",
                                     sent_at="2026-12-23T10:00:00.000Z")])
        self.assertIn("           not received by other after 10 minutes: Export format (REPLY NEEDED, message " + message_id
                      + ", sent 2026-12-23T10:00:00.000Z)\n", self.printed(dict(team="ours", unreceived=late)))
        # Received (the other team's intake moved it to done/): received everywhere, named nowhere.
        mail.settle(self.box, message_id, mail.DONE)
        self.assertIn("  " + message_id + "  sent, received  to other", self.run_mail("list"))
        self.assertEqual(json.loads(self.run_mail("show", message_id))["receipt"], "received")
        self.assertNotIn("unreceived", self.member(time.time() + mail.UNRECEIVED_SECONDS + 1))
        # Set aside as bad by the receiver: said so.
        again, said = self.send("--body", "Another", "--reply-required")
        other = derived(again, "mail")
        mail.settle(self.box, other, mail.BAD, "not readable")
        self.assertEqual(json.loads(self.run_mail("show", other))["receipt"], "refused by the receiver as bad")

    def test_a_team_whose_manager_is_not_running_is_away_at_send_in_list_and_beside_its_message(self):
        self.managers_serve = False       # the real process records: no stack runs here, so every manager is stopped
        request, said = self.send("--body", "Which version?", "--reply-required")
        message_id = derived(request, "mail")
        self.assertIn("team other is AWAY: " + mail_command.MANAGER_STOPPED + "; the message waits in its mailbox until "
                      "it is received", said)
        self.assertIn("\n  other  AWAY: " + mail_command.MANAGER_STOPPED + "  last read never  mailbox " + self.box, self.run_mail("list"))
        self.assertEqual(json.loads(self.run_mail("show", message_id))["receipt"],
                         "not received yet (team other is AWAY: " + mail_command.MANAGER_STOPPED + ")")
        # At once, not after the bound: the team cannot receive.
        member = self.member()
        self.assertEqual(member["unreceived"], [dict(message_id=message_id, team="other", subject="Export format",
                                                     sent_at="2026-12-23T10:00:00.000Z", away=mail_command.MANAGER_STOPPED)])
        self.assertIn("not received by other (AWAY: " + mail_command.MANAGER_STOPPED + "): Export format (REPLY NEEDED",
                      self.printed(member))
        self.assertEqual(member["teams_away"], {"other": mail_command.MANAGER_STOPPED})
        # Review r1 #4: received but not answered, it still waits on an AWAY team, and the sender's status says so.
        from tools import job_status
        mail.settle(self.box, message_id, mail.DONE)
        read = job_status.read(instance.settings(instance.read(self.selector)))["mail"]
        self.assertNotIn("unreceived", read)
        self.assertEqual(read["waiting_away"], [dict(team="other", away=mail_command.MANAGER_STOPPED, waiting=1)])
        self.assertIn("           waiting for team other, which is AWAY: " + mail_command.MANAGER_STOPPED
                      + " (1 reply-required message of ours unanswered)\n", self.printed(read))
        # Review r1 #2: a send's recovery publishing it again beside the receiver's done/ copy is still received.
        self.assertTrue(mail.publish(self.box, message_id, self.file(self.box, "done", message_id + ".json")))
        self.assertEqual(json.loads(self.run_mail("show", message_id))["receipt"], "received")
        self.assertNotIn("unreceived", self.member())
        # Review r2 EDGEs: the same send again names its receipt, never "waits"; declaring away with the manager
        # stopped never says mail is still received.
        _, again = self.send("--body", "Which version?", "--reply-required", request=request)
        self.assertIn("team other is AWAY: " + mail_command.MANAGER_STOPPED + "; this message: received", again)
        self.assertNotIn("waits in its mailbox", again)
        declared = self.run_mail("away", "--message", "moving")
        self.assertIn("its manager is not running either, so nothing is received until it starts", declared)
        self.assertNotIn("mail is still received", declared)
        self.run_mail("away", "--clear")
        # A manager that runs (this process's own record) is no AWAY.
        from tools import stack
        place = instance.layout("/elsewhere/other")["state"]
        with mock.patch.object(stack, "read_record", side_effect=lambda root, name: {
                "schema": stack.SCHEMA, "pid": os.getpid(), "started_at": stack.started_at(os.getpid())}
                if (str(root), name) == (place, stack.MANAGER) else None):
            config = mail_command.configured(self.state)
            self.assertIsNone(mail_command.away(config, mail_command.registered(config, "other")))
            self.assertNotIn("AWAY", self.run_mail("list").split("\n  other")[1].split("\n")[0])

    def test_an_away_notice_is_shown_to_every_sender_verbatim_until_it_is_cleared(self):
        """0F8 (owner 2026-12-27): `mail away --message TEXT [--until WHEN]` writes one `baton.mail-away/1` document
        in the root of the team's mailbox; every sender sees it verbatim, with absolute times and their ages at
        display, at `mail send` (which still delivers) and in `mail list`; `mail away --clear` ends it."""
        text = "Moving to a new box.\nAsk team third meanwhile; docs: https://example.invalid/ours"
        said = self.run_mail("away", "--message", text, "--until", "2026-12-24T09:00+01:00", at="2026-12-23T09:00:00.000Z")
        self.assertIn("team ours is AWAY: every sender sees this notice", said)
        self.assertIn("End it with: `baton-v12-stack mail away --instance " + self.selector + " --clear`", said)
        place = os.path.join(self.mine(), "away.json")
        self.assertEqual(json.loads(Path(place).read_bytes()),
                         {"schema": "baton.mail-away/1", "message": text, "set_at": "2026-12-23T09:00:00.000Z",
                          "set_by": "ours", "until": "2026-12-24T08:00:00.000Z"})
        self.assertEqual(stat.S_IMODE(os.stat(place).st_mode), 0o600)
        self.assertFalse(os.path.lexists(os.path.join(self.state, "config", "mail-away.json")), "never in the instance")
        # Its own status: absolute times only (the member stays stable between reads), the exit that ends it.
        member = self.member()
        notice = "away since 2026-12-23T09:00:00.000Z, until 2026-12-24T08:00:00.000Z: " + text
        self.assertEqual((member["away"]["states"], member["away"]["why"]),
                         ([mail.AWAY_DECLARED], notice + "; other teams see this team AWAY"))
        (clear,) = member["away"]["exits"]
        self.assertEqual(clear["command"][-4:], ["away", "--clear", "--instance", self.selector])
        # `mail list` at 10:00: the notice verbatim with its ages.
        self.assertIn("\n  ours  AWAY: away since 2026-12-23T09:00:00.000Z (1h00m ago), until 2026-12-24T08:00:00.000Z "
                      "(in 22h00m): " + text + "  last read never  mailbox", self.run_mail("list"))
        # Another team's notice, as its `mail away` writes it: the sender sees it at send, and the message is delivered.
        other = self.other_team("other2")
        mail.write_document(mail.away_path(other), mail.away_document(
            message="migrating; ask the human", set_at="2026-12-23T08:00:00.000Z", set_by="other2",
            team_name=mail_command._team_name))
        said = self.run_mail("send", "--to", "other2", "--subject", "s", "--body", "b", "--request-id", str(uuid4()))
        self.assertIn("team other2 is AWAY: away since 2026-12-23T08:00:00.000Z (2h00m ago): migrating; ask the human; the "
                      "message waits in its mailbox until it is received\n", said)
        self.assertIn("sent message ", said)
        self.assertEqual(len(mail.entries(other, mail.NEW)), 1)
        self.assertIn("  other2  AWAY: away since 2026-12-23T08:00:00.000Z (2h00m ago): migrating; ask the human  last read",
                      self.run_mail("list"))
        # An unknown version, or a time that names no real moment, is refused by every reader and said, never read as
        # no notice.
        for held, why in (({"schema": "baton.mail-away/2", "message": "m"}, "this build reads baton.mail-away/1, not "
                           "'baton.mail-away/2'"),
                          ({"schema": "baton.mail-away/1", "message": "m", "set_at": "2026-02-30T00:00:00.000Z",
                            "set_by": "other2"}, "an AWAY notice's set_at has the shape of an instant and is not one; '2026-02-30T00:00:00.000Z' names no "
                            "moment on any calendar")):
            mail.write_document(mail.away_path(other), held)
            sent = self.run_mail("send", "--to", "other2", "--subject", "s", "--body", "b", "--request-id", str(uuid4()))
            self.assertIn("team other2 is AWAY: its AWAY notice is unreadable (" + mail.away_path(other) + ": " + why, sent)
        # Cleared: senders no longer see it; rerunning is the same answer.
        os.unlink(mail.away_path(other))
        self.assertNotIn("AWAY", self.run_mail("send", "--to", "other2", "--subject", "s", "--body", "b", "--request-id", str(uuid4())))
        self.assertIn("is back", self.run_mail("away", "--clear"))
        self.assertIn("is back", self.run_mail("away", "--clear"), "rerunning is the same answer")
        self.assertFalse(os.path.lexists(place))
        self.assertNotIn("away", self.member())
        self.assertNotIn("AWAY", self.run_mail("list"))

    def test_an_away_notice_is_free_text_and_its_until_an_absolute_time(self):
        """0F8: the message is any nonblank text (several lines included); `--until` is an absolute time with its zone,
        a time without one (the near miss) refused like a duration, each refusal naming the command to rerun."""
        for argv, said, fill in (
                (("--message", " \n "), "an AWAY message is nonblank UTF-8 text of at most 4096 bytes", ["<text>"]),
                (("--message", "x" * 4097), "an AWAY message is nonblank UTF-8 text", ["<text>"]),
                (("--message", "back soon", "--until", "tomorrow"), "--until is 'tomorrow'; it is an absolute time with its zone",
                 ["<text>", "<when>"]),
                (("--message", "back soon", "--until", "2026-12-24T08:00"), "--until is '2026-12-24T08:00'; it is an absolute",
                 ["<text>", "<when>"])):
            with self.subTest(argv=argv):
                refusal = self.refused("away", *argv)
                self.assertIn(said, str(refusal))
                self.assertEqual(refusal.exits[0]["fill"], fill)
        refusal = self.refused("away", "--clear", "--until", "2026-12-24T08:00Z")
        self.assertIn("--until goes with --message", str(refusal))
        self.assertEqual(refusal.exits[0]["command"][-1], "--clear")
        self.assertFalse(os.path.lexists(mail.away_path(self.mine())))

    def test_an_unconfirmed_away_notice_names_a_retry_that_parses(self):
        """0F8 (review r1 #10): a write that is not confirmed names the same command again, each value by the one option
        rule (`--message=--clear` stays a message and parses), a message of several lines as a fill."""
        with mock.patch.object(mail, "write_document", side_effect=OSError("SIMULATED: the sync failed")):
            one = self.refused("away", "--message=--clear", "--until", "2026-12-24T08:00Z")
            several = self.refused("away", "--message", "a\nb")
            tabbed = self.refused("away", "--message", "a\tb")
        self.assertIn("is not confirmed (SIMULATED: the sync failed); rerun it", str(one))
        command = one.exits[0]["command"]
        self.assertEqual(command[command.index("away"):], ["away", "--instance", self.selector, "--message=--clear",
                                                           "--until", "2026-12-24T08:00Z"])
        self.assertIn("team ours is AWAY", self.run_mail(*command[command.index("away"):]))
        self.assertEqual(json.loads(Path(mail.away_path(self.mine())).read_bytes())["message"], "--clear")
        for refusal in (several, tabbed):
            self.assertEqual((refusal.exits[0]["command"][-2:], refusal.exits[0]["fill"]), (["--message", "<text>"], ["<text>"]))

    def test_a_sender_sees_when_the_team_last_read_its_mail(self):
        """0F8: `mail send` (and each broadcast copy) and `mail list` say when the receiving team last read its mail
        (Job 0K3: its mailbox's `last-read` record), an absolute time with its age at display, or `never` for a team that
        never read it."""
        self.other_team("other2")
        said = self.run_mail("send", "--to", "other2", "--subject", "s", "--body", "b", "--request-id", str(uuid4()))
        self.assertIn("team other2 last read never\n", said)
        self.assertIn("  other2  last read never  mailbox", self.run_mail("list"))
        self.other_team("other2", last_read="2026-12-23T09:30:00.000Z")
        sent = self.run_mail("send", "--to", "other2", "--subject", "s", "--body", "b", "--request-id", str(uuid4()))
        self.assertIn("team other2 last read 2026-12-23T09:30:00.000Z (30m00s ago)\n", sent)
        self.assertIn("  other2  last read 2026-12-23T09:30:00.000Z (30m00s ago)  mailbox", self.run_mail("list"))
        broadcast = self.run_mail("send", "--to-all", "--subject", "s", "--body", "b", "--request-id", str(uuid4()))
        self.assertIn(" (team other2 last read 2026-12-23T09:30:00.000Z (30m00s ago))\n", broadcast)
        self.assertIn(" (team other last read never)\n", broadcast)
        # An entry whose last read is no time is refused by every reader, never read as `never`.
        place = os.path.join(self.config_root, "mail", "registry", "other2.json")
        Path(place).write_text(json.dumps(dict(json.loads(Path(place).read_text()), last_read="5m")))
        refusal = self.refused("send", "--to", "other2", "--subject", "s", "--body", "b", "--request-id", str(uuid4()))
        self.assertIn("the registered last_read is a durable instant in the frozen 0000-00-00T00:00:00.000Z grammar; "
                      "this is '5m'", str(refusal))
        # Job 0K3: a last-read record of another version, or whose time is none, is said unknown, never `never`.
        box = self.other_team("other2")
        for bad in ({"schema": "baton.mail-last-read/2", "last_read": "2026-12-23T09:30:00.000Z"},
                    {"schema": "baton.mail-last-read/1", "last_read": "5m"}):
            Path(mail.last_read_path(box)).write_text(json.dumps(bad))
            self.assertIn("  other2  last read unknown (" + mail.last_read_path(box) + ": ", self.run_mail("list"))
        # Registration and its refresh keep the last read (review r1 #2) and write the six members 12.14.14 reads.
        config = mail_command.configured(self.state)
        self.assertIsNone(mail.last_read(config["mailbox"], mail_command.registered(config, "ours")))
        mail_command.record_read(instance.read(self.selector), lambda: "2026-12-23T09:40:00.000Z")
        for again in (lambda: self.set_up(), lambda: mail_command.serving_registration(
                instance.layout(self.state)["deployment"], clock=lambda: "2026-12-23T09:50:00.000Z")):
            again()
            self.assertEqual(mail.last_read(config["mailbox"], mail_command.registered(config, "ours")),
                             "2026-12-23T09:40:00.000Z")
            assert_12_14_14_reads(self, mail_command.registry_place(config, "ours"))

    def test_an_entry_12_14_16_wrote_with_its_last_read_is_read_and_rewritten_with_the_six_members(self):
        """Job 0K3 (Drift, 2026-12-29): 12.14.15/16 wrote `last_read` into the shared registry entry, which 12.14.14
        refuses (`mail send --to` that team, `mail list`). Such an entry is still read here, its time shown until the
        team's own record exists, and the team's next registry write rewrites it with exactly the six members."""
        config = mail_command.configured(self.state)
        place = mail_command.registry_place(config, "ours")
        Path(place).write_text(json.dumps(dict(json.loads(Path(place).read_bytes()), last_read="2026-12-23T09:30:00.000Z")))
        self.assertIn("  ours  last read 2026-12-23T09:30:00.000Z (30m00s ago)  mailbox", self.run_mail("list"))
        mail_command.serving_registration(instance.layout(self.state)["deployment"], clock=lambda: "2026-12-23T09:50:00.000Z")
        assert_12_14_14_reads(self, place)
        self.assertIn("  ours  last read never  mailbox", self.run_mail("list"))      # nothing migrated (owner 2026-12-29)
        mail_command.record_read(instance.read(self.selector), lambda: "2026-12-23T09:58:00.000Z")
        assert_12_14_14_reads(self, place)
        self.assertIn("  ours  last read 2026-12-23T09:58:00.000Z (2m00s ago)  mailbox", self.run_mail("list"))
        # A mailbox set up as the registry directory itself: its last-read record is no team's entry.
        mail.record_last_read(config["registry"], "2026-12-23T09:58:00.000Z")
        self.assertEqual((sorted(mail_command.registry(config)[0]), mail_command.registry(config)[1]), (["other", "ours"], {}))


if __name__ == "__main__":
    unittest.main()
