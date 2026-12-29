"""`mail setup|send|receive|list|show|settle` (Job 092 slices M1, M2 and M3, owner approval 2026-12-23; v12/docs/MAIL.md).

`setup` gives this instance's team a mailbox (`<config root>/mail/mailboxes/<team>/` unless named), writes the
instance's one mail configuration (`<instance>/config/mail.json`) and the team's registry entry
(`<config root>/mail/registry/<team>.json`); the manager rewrites that entry when it starts serving
(`serving_registration`), so an idle team stays findable. `send` composes one `baton.mail/1` message, persists it in
this team's `outgoing/`, records it as an `out` post in the thread `mail-<thread>` on its conversation Job (`--job J`,
or a new parked Job titled with the subject and labelled `mail` and `later`), publishes it into the receiving team's
`new/` once and moves its own copy to `sent/`. A rerun under the same request id publishes the same bytes. `list`
names the registered teams and this team's sent messages; `show` prints one of them.

`settle` (M3) records the owner's statement that a received message a Run did not handle needs no worker, so it
no longer holds that Run before INTEGRATE (`job_manager/mail_delivery.py`).

`receive` (M2) records every message waiting in this team's `new/` on its conversation Job, as the serving manager
does between two sweeps (`tools/mail_intake.py`). Nothing here reads another team's mailbox beyond checking that its
`new/` is a private directory.
"""
import argparse
import hashlib
import os
import sys
import time

from baton_v12 import exits
from tools import command_errors

PROG = "baton-v12-stack mail"
VERBS = {
    "setup": "Give this instance's team a mailbox and register it, so other teams can send it mail. Needs a registered "
             "project (`catalog register-project`; with no worker it registers on the instance's integration target).",
    "send": "Send one message to another team, or (--to-all) the same message to every other registered team, recorded on "
            "its conversation Job.",
    "receive": "Record the messages waiting for this team on their conversation Jobs (the serving manager does it too).",
    "list": "List the registered teams, each with its AWAY notice and when it last read its mail, and the messages this "
            "team sent.",
    "show": "Print one message this team sent, with whether its publication is confirmed; or, with --job J, the Job's whole "
            "mail conversation.",
    "settle": "Settle a received message a Run did not handle, with your statement, so it no longer holds the Run.",
    "away": "Set this team's AWAY notice (--message TEXT, optionally --until WHEN), which every sender sees verbatim at "
            "send and in `mail list`; end it with --clear. Set it before your team goes down.",
}
VERB = "mail send"
# One request id, one complete request (05Q): the canonical argument set of `mail send` and how a refusal names each.
FLAGS = dict(to="--to", to_all="--to-all", subject="--subject", body_sha256="--body-file/--body", reply_to="--reply-to", thread="--thread",
             job="--job", regarding="--regarding", closes="--closes", reply_required="--reply-required")
# The recording act's own request (one Authority transaction: capture, thread, post), derived from the send's id.
RECORD_VERB = "mail record"
RECORD_FLAGS = dict(message_id="the message", job="--job", thread="the thread")
SETTLE_VERB = "mail settle"
SETTLE_FLAGS = dict(message="MSG", job="--job", reason="--reason")


def parser():
    held = command_errors.ArgumentParser(
        prog=PROG, formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Cross-team mail: teams on this host exchange messages (baton.mail/1); each message is a post on "
                    "the Job it is about. Set up once with `mail setup --instance I`. Put the verb first, then --help.")
    verbs = held.add_subparsers(dest="verb", required=True, metavar="VERB")
    for verb, purpose in VERBS.items():
        one = verbs.add_parser(verb, help=purpose, description=purpose)
        one.add_argument("--instance", metavar="I", help="the instance's instance.json (default: this command's own)")
        if verb == "setup":
            one.add_argument("--team", help="the team name, only for an instance installed without `--team`")
            one.add_argument("--mailbox", metavar="DIR", help="the mailbox (default <config root>/mail/mailboxes/TEAM)")
            one.add_argument("--registry", metavar="DIR", help="the registry every team of this host shares "
                                                               "(default <config root>/mail/registry)")
            one.add_argument("--project", help="the project new conversation Jobs belong to (UUID or name; omitted, "
                                               "the only registered one)")
        if verb == "send":
            receiver = one.add_mutually_exclusive_group(required=True)
            receiver.add_argument("--to", metavar="TEAM", help="the receiving team, as registered")
            # 089 (owner 2026-12-27): instance-wide notices (a policy change, ...) to every team at once.
            receiver.add_argument("--to-all", action="store_true",
                                  help="broadcast: one copy to EVERY other team in the shared registry, each its own "
                                  "message and thread on ONE new conversation Job here (each team's replies come back "
                                  "to its thread there); each receiving team gets it on a Job of its own. Not with "
                                  "--job, --thread, --reply-to or --closes. A team whose mailbox refuses is named with "
                                  "its fix; rerunning the same command (the same request id) delivers to the teams "
                                  "not yet delivered and to no other")
            one.add_argument("--subject", required=True, help="one line, at most 200 characters")
            given = one.add_mutually_exclusive_group(required=True)
            given.add_argument("--body-file", metavar="F", help="the message text, a UTF-8 file of at most 14800 bytes")
            given.add_argument("--body", metavar="TEXT", help="the message text; `-` reads it from standard input")
            one.add_argument("--reply-to", action="append", default=[], metavar="MSG",
                             help="a message this one answers (repeatable, at most 16, one thread); needs --job")
            one.add_argument("--thread", metavar="T", help="continue thread T without answering a message; needs --job")
            one.add_argument("--job", metavar="J", help="the conversation Job: the message is posted in its mail-<thread> "
                                                        "thread and replies come back there. Omitted, a new parked Job "
                                                        "titled with the subject is captured (labels mail, later)")
            one.add_argument("--regarding", action="append", default=[], metavar="TEAM/JOB",
                             help="a Job (of any team) this message is about (repeatable, at most 8)")
            one.add_argument("--closes", action="store_true", help="this message closes the thread (it asks nothing: "
                             "never with --reply-required)")
            one.add_argument("--reply-required", action="store_true",
                             help="REPLY NEEDED: the other team owes an answer (`mail send --reply-to` this message) and "
                             "sees it as an act due until it replies; without it the message is FYI, new until read")
            command_errors.request_id(one, required=True)
        if verb == "show":
            one.add_argument("message", metavar="MSG", nargs="?", help="the id of a message this team sent")
            one.add_argument("--job", metavar="J", help="instead: the Job's whole mail conversation, thread by thread, with "
                                                        "what is for us, what waits for the other team and what is closed")
        if verb == "away":
            # 0G9/0F8 (owner 2026-12-27): a team that cannot answer for a while says so; senders see it AWAY.
            chosen = one.add_mutually_exclusive_group(required=True)
            chosen.add_argument("--message", metavar="TEXT", help="set this team's AWAY notice: free text, shown to "
                                "every sender verbatim (who to ask instead, when you are back, what is running, links)")
            chosen.add_argument("--clear", action="store_true", help="end the AWAY notice: this team is back")
            one.add_argument("--until", metavar="WHEN", help="with --message: until when, an absolute time with its "
                             "zone (e.g. 2026-12-29T08:00Z); shown beside the notice")
        if verb == "settle":
            one.add_argument("message", metavar="MSG", help="the received message's id")
            one.add_argument("--job", required=True, metavar="J", help="the conversation Job holding the message")
            one.add_argument("--reason", required=True, metavar="TEXT",
                             help="your statement: why no worker needs to handle it (recorded as a post)")
            command_errors.request_id(one, required=True)
    return held


def _team_name(value):
    from tools import instance_name
    return instance_name.project_name(value)


def _shown(selector):
    from tools import stack_command
    return stack_command.typed(selector)


def _refusal(message, *exit_list):
    return exits.attach(command_errors.CommandRefusal(message), list(exit_list))


def _setup_words(selector, **extra):
    from baton_v12 import mail
    return mail.setup_words(_shown(selector), **extra)


def _setup_exit(selector, text="set up mail for this instance", **extra):
    return _step("setup", _setup_words(selector, **extra), text)


def _taking(config):
    """The operands of the `mail setup` that (re)registers this instance for its configured team: the team and the
    project always, so an installation without a recorded team gets the `--team` it needs (review 09N r2 EDGE)."""
    return dict(team=config["team"], project=config["project"])


def _relayed(failure, *exit_list):
    """A MailRefusal said as a command refusal, carrying `exit_list`."""
    raise _refusal(str(failure), *exit_list) from None


# -- configuration and registry ---------------------------------------------------------------------------------


def config_root():
    from tools import provider_checks
    return str(provider_checks.config_root())


def config_place(destination):
    from baton_v12 import mail
    return mail.config_path(destination)


def configured(destination):
    """This instance's mail configuration (`baton.mail-config/1`), or None when mail is not set up."""
    from baton_v12 import mail
    return mail.configured(destination, _team_name)


def _owned(document, verb):
    """Refuse, before anything is read or written, an instance that does not own its team's mail now (review r1
    EDGE, r2 EDGE 1: retired, or awaiting its load); the exit runs `mail <verb>` on the instance the team name names."""
    from tools import instance
    notice = instance.team_notice(document)
    if notice is not None:
        raise _refusal("this instance does not own team " + str(document.get("team")) + "'s mail now (" + notice + "); use the "
                       "instance its team name names. Nothing was changed.",
                       _step(verb, ["mail", verb, "--instance", owning_instance(document)], "use the team's live instance"))


def _configured(selector, document):
    """This instance's mail configuration, refused when mail is not set up or when this instance does not own its
    team's mail now (review r1 EDGE: a retired instance, or one awaiting its load, never reads or writes the mailbox
    the live instance owns)."""
    from baton_v12 import mail
    destination = document["destination"]
    _owned(document, "list")
    try:
        held = configured(destination)
    except mail.MailRefusal as failure:
        _relayed(failure, _setup_exit(selector, "write the configuration again"))
    if held is None:
        raise _refusal("mail is not set up for this instance (" + config_place(destination) + " is absent); set it up "
                       "first. Nothing was changed.", _setup_exit(selector))
    try:
        notice = owner_notice(document, held)
    except mail.MailRefusal as failure:
        _relayed(failure, _setup_exit(selector, "register this team again"))
    if notice is not None:
        entry = registered(held, held["team"])
        there = [_step("there", ["mail", "list", "--instance", entry["instance"]], "use the instance the registry "
                       "names")] if entry is not None else []
        raise _refusal("this instance does not own team " + held["team"] + "'s mail now (" + notice + "). Nothing was "
                       "changed.", *there,
                       _setup_exit(selector, "register this instance for the team (its own explicit act)",
                                   **_taking(held)))
    return held


def owner_notice(document, config):
    """None when this instance owns its team's mail now; else why not. RULE 3 (copilot 2026-12-23): OWNERSHIP IS
    POSITIVE. Only the instance the team's registry entry names owns its mail, and only while its 08D team name does
    not name another installation (`instance.team_notice`). A missing entry is no ownership: only `mail setup` (its
    own explicit act) writes one."""
    from tools import instance
    notice = instance.team_notice(document) or moved_aside(document, config)
    if notice is not None:
        return notice
    entry = registered(config, config["team"])
    if entry is None:
        return ("team " + config["team"] + " has no registry entry in " + config["registry"] + ", so no instance owns "
                "its mail")
    if entry["instance"] != owning_instance(document):
        return ("taken over: the registry entry of team " + config["team"] + " names the instance " + entry["instance"]
                + ", which ran `mail setup` for it")
    return None


def moved_aside(document, config):
    """None, or why this instance is a copy beside the one its team name names (review J15B r1, rule B): `instance
    import`'s `.before-import` lies in the same project directory, so it reaches the same registry path through the
    team name; the name must resolve to THIS instance. Ownership (`owner_notice`) and `mail setup` (`register`) both
    ask it."""
    from tools import instance
    own, named = instance.layout(document["destination"])["instance"], owning_instance(document)
    if os.path.realpath(named) == os.path.realpath(own):
        return None
    return ("moved aside: the team name of team " + config["team"] + " names the instance " + os.path.realpath(named)
            + "; this instance (" + own + ") is kept as it was")


def mailbox_state(destination, now=None):
    """092 M4: instance `destination`'s mailbox as the shared status read composes its `mail` member
    (`work_views.mail_member`): None when mail is not set up; `{team, waiting_intake, bad, unconfirmed}` while this
    instance owns its team's mail (`owner_notice`); else `{team?, unavailable}` saying why it was not read.
    0G9, each only when there is one: `away` while this team is AWAY (`own_away`); `teams_away` {team: why} of every
    other registered team that is AWAY (`away`), which the shared read sets beside the messages waiting on it; and
    `unreceived` while a reply-required message of ours is not received (`unreceived`). Every value is stable between
    reads (no age), so the publisher's mark (`stack.mail_mark`) moves only when one of them does."""
    from baton_v12 import mail
    from tools import instance
    team = {}
    try:
        config = configured(destination)
        if config is None:
            return None
        team = {"team": config["team"]}
        document = instance.read(instance.layout(destination)["instance"])
        notice = owner_notice(document, config)
        if notice is not None:
            return dict(team, unavailable="mailbox not read here: " + notice)
        held = dict(team, waiting_intake=len(mail.entries(config["mailbox"], mail.NEW)),
                    bad=len(mail.entries(config["mailbox"], mail.BAD)),
                    unconfirmed=len(mail.entries(config["mailbox"], mail.OUTGOING)))
        away_now = own_away(document, config)
        others = {name: why for name, entry in sorted(teams(config).items()) if name != config["team"]
                  for why in (away(config, entry),) if why}
        late = unreceived(config, time.time() if now is None else now, others)
        return dict(held, **({"away": away_now} if away_now else {}), **({"teams_away": others} if others else {}),
                    **({"unreceived": late} if late else {}))
    except (mail.MailRefusal, instance.InstanceRefusal, OSError, ValueError) as failure:
        return dict(team, unavailable="mailbox unreadable: " + str(failure))


# -- AWAY and receipt (0G9, owner 2026-12-27) -------------------------------------------------------------------
# A team that cannot receive -- its instance's manager is not running, or it declared itself away (`mail away`) --
# shows as AWAY to every sender: at `mail send`, in `mail list`'s registered teams and in the sender's status beside a
# message waiting on it; and on its own status, with the exits that end it. ONE classification (`away_causes`) serves
# both sides, and keeps both causes when both hold.


MANAGER_STOPPED = "its manager is not running, so nothing in its mailbox is received"


def manager_stopped(destination):
    """0G9: THE ONE "can this instance receive" read: whether instance `destination`'s manager (the serving manager,
    which receives) is positively not running (`stack.manager_stopped` of its stack root)."""
    from tools import instance, stack
    return stack.manager_stopped(instance.layout(destination)["state"])


def when(stamp, now):
    """0F8: an absolute UTC time as a sender sees it, with its age (or how far ahead it is) at `now`, the display's own
    time: `2026-12-27T10:00:00.000Z (2h05m ago)`, `... (in 3h00m)`; the time alone when `now` is None."""
    from tools.job_observation import _duration, _elapsed
    if now is None:
        return stamp
    ago, ahead = _elapsed(stamp, now, None), _elapsed(now, stamp, None)
    return stamp + (" (" + _duration(ago) + " ago)" if ago is not None else " (in " + _duration(ahead) + ")" if ahead else "")


def notice_words(held, now=None):
    """0F8: one AWAY notice (`mail.declared_away`) in words: since when, until when when it says, then its message
    verbatim. Ages only with `now` (a sender's display); status passes none, so its member stays stable."""
    return ("away since " + when(held["set_at"], now) + (", until " + when(held["until"], now) if "until" in held else "")
            + ": " + held["message"])


def away_causes(mailbox, destination, now=None):
    """0G9/0F8: THE ONE AWAY CLASSIFICATION of the team whose mailbox is `mailbox` and instance `destination`:
    [(state, why)] of each cause that holds now (`mail.AWAY_STATES`), both kept -- it set an AWAY notice
    (`mail.declared_away` in its mailbox; an unreadable notice says so), and its manager is not running
    (`manager_stopped`). [] when it can receive; an instance that cannot be read proves nothing. `now` adds ages
    (`notice_words`)."""
    from baton_v12 import mail
    causes = []
    try:
        held = mail.declared_away(mailbox, _team_name)
        if held is not None:
            causes.append((mail.AWAY_DECLARED, notice_words(held, now)))
    except mail.MailRefusal as failure:
        causes.append((mail.AWAY_DECLARED, "its AWAY notice is unreadable (" + str(failure) + ")"))
    try:
        if manager_stopped(destination):
            causes.append((mail.AWAY_STOPPED, MANAGER_STOPPED))
    except OSError:
        pass
    return causes


def away(config, entry, now=None):
    """0G9: why registered team `entry` (its registry entry in `config`'s registry) is AWAY now (`away_causes` of the
    instance the entry names, joined), or None."""
    return "; ".join(why for _, why in away_causes(entry["mailbox"], os.path.dirname(entry["instance"]), now)) or None


def presence(entry, now):
    """0F8: when registered team `entry` last read its mail (`mail.last_read` of the mailbox it names; Job 0K3), as a
    sender sees it at `now`: `last read <time> (N ago)`, `last read never`, or why it is unknown."""
    from baton_v12 import mail
    try:
        held = mail.last_read(entry["mailbox"], entry)
    except mail.MailRefusal as failure:
        return "last read unknown (" + str(failure) + ")"
    return "last read " + (when(held, now) if held is not None else "never")


CARRIED_AWAY, CARRIED_REGISTRY = "mail-away.json", "mail-registry.json"
CARRIED = (CARRIED_AWAY, CARRIED_REGISTRY)


def carried(destination):
    """0F8: [(part name beside the instance, place)] of the team's mail documents an export carries from the shared mail
    root -- its AWAY notice (`mail.away_path`) and its registry entry (Job 0K3: never its last read) -- each a regular
    file when present; none when mail is not set up or its configuration cannot be read (check-dump names that)."""
    from baton_v12 import mail
    try:
        config = configured(destination)
    except mail.MailRefusal:
        return []
    if config is None:
        return []
    return [(name, place) for name, place in zip(CARRIED, (mail.away_path(config["mailbox"]), registry_place(config, config["team"])))
            if os.path.isfile(place) and not os.path.islink(place)]


def read_away(place):
    """0F8: the AWAY notice at `place` (`mail.read_away`, this build's team names); check-dump's validator."""
    from baton_v12 import mail
    return mail.read_away(place, _team_name)


def registry_file(place):
    """0F8: the registry entry at `place` (`mail.registry_file`, this build's team names); check-dump's validator."""
    from baton_v12 import mail
    return mail.registry_file(place, _team_name)


def registry_bytes(payload, what):
    """Job 0K3: a carried registry entry as this release writes it (`mail.registry_bytes`, this build's team names)."""
    from baton_v12 import mail
    return mail.registry_bytes(payload, what, _team_name)


def carried_registry(place):
    """Job 0K3: the bytes an export carries of the team's registry entry at PLACE (`registry_bytes`), or None when
    this build cannot read it as an entry: the file is then carried unchanged and check-dump names why."""
    from baton_v12 import mail
    try:
        payload = mail.read_file(place)
        return None if payload is None else registry_bytes(payload, place)
    except mail.MailRefusal:
        return None


def record_read(document, clock):
    """0F8: THE ONE RECORD that this instance's team read its mail now (`mail show`, `mail receive`, the serving
    manager's intake): its registry entry rewritten, seen and read now (`register`, `read`), only while this instance
    owns the team's mail (`owner_notice`). It never fails the read: a failure (an entry this build cannot read
    included, which is then left as it is) is said on standard error."""
    from baton_v12 import mail
    try:
        config = configured(document["destination"])
        if config is None or owner_notice(document, config) is not None:
            return None
        return register(document, config, clock=clock, read=True)
    except (mail.MailRefusal, OSError) as failure:
        print("when this team last read its mail is not recorded: " + str(failure), file=sys.stderr, flush=True)
        return None


def own_away(document, config):
    """0G9: this team's own AWAY as its status shows it (`away_causes`) -- `{states, why, exits}`, every cause kept,
    the exits as data naming this instance's own command: for a stopped manager its lifecycle `start` and `mail
    receive` (receiving by hand), for a notice `mail away --clear` -- or None."""
    from baton_v12 import mail
    from tools import instance
    causes = away_causes(config["mailbox"], document["destination"])
    if not causes:
        return None
    places, identity = instance.layout(document["destination"]), document.get("identity")
    states = [state for state, _ in causes]
    found = []
    if mail.AWAY_STOPPED in states:
        found += [exits.exit("start", instance.lifecycle_argv(places, "start", instance.channel(document), identity),
                             "start this instance; its manager receives the waiting mail"),
                  exits.exit("receive", instance.own_argv(places, ["mail", "receive"], identity),
                             "or receive the waiting mail by hand now")]
    if mail.AWAY_DECLARED in states:
        found.append(exits.exit("clear", instance.own_argv(places, ["mail", "away", "--clear"], identity), "end the AWAY notice"))
    return dict(states=states, why="; ".join(why for _, why in causes) + "; other teams see this team AWAY", exits=found)


def unreceived(config, now, teams_away):
    """0G9: our reply-required messages a registered team has not received -- each still in its mailbox's new/ and in
    neither done/ nor bad/ (`mail.receipt`), addressed to that team -- once `mail.UNRECEIVED_SECONDS` passed since its
    publication, or at once while that team is AWAY (`teams_away`, {team: why}): `{message_id, team, subject, sent_at,
    away?}` each, by team then message; [] when none. Only names are listed there, and only our own copy is opened. A
    team whose new/ cannot be listed is skipped (its receipt is unknown, not missing)."""
    from baton_v12 import mail
    sent = set(mail.entries(config["mailbox"], mail.SENT))
    found = []
    if not sent:
        return found
    for team, entry in sorted(teams(config).items()):
        if team == config["team"]:
            continue
        try:
            waiting = sorted(sent.intersection(mail.entries(entry["mailbox"], mail.NEW)))
        except (mail.MailRefusal, OSError):
            continue
        why = teams_away.get(team)
        for message_id in waiting:
            try:
                envelope = mail.parse_envelope(mail.read_file(os.path.join(config["mailbox"], mail.SENT, mail.message_file(message_id)),
                                                              mail.MAX_ENVELOPE_BYTES) or b"", _team_name)
                published = mail.written_at(entry["mailbox"], mail.NEW, message_id)
            except (mail.MailRefusal, OSError):
                continue
            if (envelope["to"]["team"] != team or mail.kind(envelope) != mail.REPLY_NEEDED or published is None
                    or mail.receipt(entry["mailbox"], message_id) != mail.NOT_RECEIVED
                    or (why is None and now - published < mail.UNRECEIVED_SECONDS)):
                continue
            found.append(dict(message_id=message_id, team=team, subject=envelope["subject"],
                              sent_at=envelope["created_at"], **({"away": why} if why else {})))
    return found


def receipt_of(config, team, message_id):
    """0G9: what the sender knows of message `message_id` it published to `team`: its receipt in that team's mailbox
    (`mail.receipt`), "not received yet" naming the team's AWAY when it is; the registry entry unreadable says so."""
    from baton_v12 import mail
    try:
        entry = registered(config, team)
    except mail.MailRefusal as failure:
        return "receipt unknown: " + str(failure)
    if entry is None:
        return "receipt unknown: team " + team + " is no longer registered"
    said = mail.receipt(entry["mailbox"], message_id)
    why = away(config, entry) if said == mail.NOT_RECEIVED else None
    return said + (" (team " + team + " is AWAY: " + why + ")" if why else "")


def owning_instance(document):
    """The instance.json the registry names for this instance: through its team name (08D) when it records one, so
    the entry stays right across a move; else its own."""
    from tools import instance, instance_name
    team = document.get("team")
    if team:
        folder, _ = instance_name.beside(document["destination"])
        return os.path.join(folder, team, instance_name.HOME, instance_name.FILENAME)
    return instance.layout(document["destination"])["instance"]


def registry_place(config, team):
    from baton_v12 import mail
    return mail.registry_path(config, team)


def registered(config, team):
    """The registry entry of `team`, or None."""
    from baton_v12 import mail
    return mail.registered(config, team, _team_name)


def teams(config):
    """Every registered team's entry, by team name; an unreadable entry is skipped (an unlistable registry: none)."""
    from baton_v12 import mail
    try:
        return registry(config)[0]
    except mail.MailRefusal:
        return {}


def registry(config):
    """({team: entry} of every readable registry entry, {team: why} of each entry named like a team that cannot be
    read), both by team name. `teams` skips the second; a broadcast (089) names each. An absent registry lists no team;
    one that cannot be listed refuses (MailRefusal), never read as empty."""
    from baton_v12 import mail
    try:
        names = sorted(one[:-5] for one in os.listdir(config["registry"]) if one.endswith(".json")
                       and not one.startswith("."))
    except FileNotFoundError:
        return {}, {}
    except OSError as failure:
        raise mail.MailRefusal("cannot list the registry " + config["registry"] + " ("
                               + (failure.strerror or type(failure).__name__) + ")") from None
    held, unreadable = {}, {}
    for name in names:
        if not _team_name(name):
            continue
        try:
            one = registered(config, name)
        except mail.MailRefusal as failure:
            unreadable[name] = str(failure)
            continue
        if one is not None:
            held[name] = one
    return held, unreadable


def register(document, config, *, clock, take=False, read=False):
    """Write this team's registry entry (seen now; 0F8 `read`: read now too, else its last read kept). A different
    mailbox already registered for the team refuses. Only `mail setup` (`take`) may write over an entry another
    instance holds: a manager's registration or refresh never takes the team back (review 09N r1 C-c)."""
    from baton_v12 import mail
    from tools import instance
    notice = instance.team_notice(document) if take else owner_notice(document, config)
    if notice is not None:
        raise mail.MailRefusal("this instance does not own team " + str(document.get("team")) + "'s mail now (" + notice
                               + "), so it registers nothing")
    return _entry_written(document, config, handover(document, config) if take else registered(config, config["team"]), clock,
                          read=read)


def handover(document, config, source=None):
    """THE ONE DECISION whether team `config["team"]`'s registry entry may name DOCUMENT's instance (copilot rule,
    J15B r4). Nothing is changed here. Returns the entry there (None when there is none) when it may; otherwise raises a
    MailRefusal carrying the working exits: stop the current owner, or `mail setup` on the instance that should own it.
      - a copy moved aside (`moved_aside`, the `.before-import` copy) never may;
      - `mail setup` (SOURCE None) is the owner's explicit act and may, as before;
      - an import (SOURCE: the dump's identity, its `destination` and `authority_uuid`) takes the entry ONLY from its
        exact source: the owner the entry names, read through its selector, carries the dump's Authority UUID, lies at
        the dump's own destination, and is stopped. Any other owner -- another Authority, another installation of
        this one (a later move), a live one -- keeps it."""
    from pathlib import Path
    from baton_v12 import exits, mail
    from tools import instance, stack
    here = instance.layout(document["destination"])["instance"]
    setup = _step("mail setup", _setup_words(here, **_taking(config), mailbox=config["mailbox"], registry=config["registry"]),
                  "make this instance the team's mail owner, once its owner is stopped")

    def refused(why, *found):
        raise exits.attach(mail.MailRefusal("team " + config["team"] + "'s registry entry stays as it is: " + why), [*found, setup])
    aside = moved_aside(document, config)
    if aside is not None:
        named = os.path.realpath(owning_instance(document))
        raise exits.attach(mail.MailRefusal("this instance does not own team " + config["team"] + "'s mail now ("
                                            + aside + "), so it registers nothing"),
                           [_step("mail setup", _setup_words(named, **_taking(config)), "set up mail on the instance the team name names")])
    earlier = registered(config, config["team"])
    if source is None or earlier is None or earlier["instance"] == owning_instance(document):
        return earlier
    try:
        owner = instance.read(os.path.realpath(earlier["instance"]))
    except instance.InstanceRefusal as failure:
        refused("its owner " + earlier["instance"] + " cannot be identified (" + str(failure) + ")")
    places = instance.layout(owner["destination"])
    if owner.get("authority_uuid") != source.get("authority_uuid"):
        refused("it is owned by " + owner["destination"] + ", another Authority than this dump's")
    if os.path.realpath(owner["destination"]) != os.path.realpath(source.get("destination") or ""):
        refused("it is owned by " + owner["destination"] + ", not by " + str(source.get("destination"))
                + ", which this dump was exported from")
    if stack.serving(Path(places["state"])):
        refused("its owner " + owner["destination"] + " is serving", exits.exit(
            "stop", instance.lifecycle_argv(places, "stop", instance.channel(owner), owner.get("identity")), "stop the team's current owner"))
    return earlier


def _entry_written(document, config, earlier, clock, read=False):
    """Write team `config["team"]`'s registry entry for this instance, seen now; EARLIER, the entry there, must name the
    same mailbox (one team has one mailbox). 0F8: when READ, the team's last read is recorded now
    (`mail.record_last_read`). Job 0K3: the entry has exactly the six members every release on a host reads
    (`mail.registry_entry`), so an entry 12.14.15/16 wrote with `last_read` is rewritten without it."""
    from baton_v12 import mail
    if earlier is not None and earlier["mailbox"] != config["mailbox"]:
        raise mail.MailRefusal("team " + config["team"] + " is registered with the mailbox " + earlier["mailbox"]
                               + " (by " + earlier["instance"] + "), not " + config["mailbox"] + "; one team has one "
                               "mailbox")
    now = clock()
    entry = mail.registry_entry(team=config["team"], mailbox=config["mailbox"], instance=owning_instance(document),
                                seen_at=now, team_name=_team_name)
    if read:
        mail.record_last_read(config["mailbox"], now)
    mail.make_private(config["registry"])
    mail.write_document(registry_place(config, config["team"]), entry)
    return entry


def _clock():
    from baton_v12.authority.core import _utc_now
    return _utc_now


def serving_destination(config_path=None):
    """THE SERVING MANAGER'S INSTANCE: the destination of its deployment configuration (`config_path`, else the
    stack's configuration environment), or None. Registration and intake both ask it."""
    if config_path is None:
        from tools.stack import CONFIG_ENV
        config_path = os.environ.get(CONFIG_ENV)
    return os.path.dirname(os.path.abspath(config_path)) if config_path else None


def unread(entry, reply_required=False):
    """The formats a message of this build needs that a registered team does not read (empty: it reads them all):
    `baton.mail/1`, and (0C1) for a reply-required message the kind (`mail.READS_KIND`; an FYI needs no more)."""
    from baton_v12 import mail
    return [one for one in (mail.SCHEMA,) + ((mail.READS_KIND,) if reply_required else ()) if one not in entry["reads"]]


def serving_registration(config_path=None, *, clock=None, stream=None):
    """The manager's serve-start registration (r1 C-a): an instance with mail set up rewrites its registry entry when
    its manager starts serving, whether or not it has any Job or mail. Never stops serving: a failure is said once,
    with the setup command that repairs it."""
    from baton_v12 import mail
    from tools import instance
    destination = serving_destination(config_path)
    if destination is None:
        return None
    selector = instance.layout(destination)["instance"]
    config = None
    try:
        config = configured(destination)
        if config is None:
            return None
        return register(instance.read(selector), config, clock=clock or _clock())
    except (mail.MailRefusal, instance.InstanceRefusal, OSError) as failure:
        print("mail registration refused: " + str(failure) + "; repair it with "
              + command_errors.command_text(_setup_words(selector, **(_taking(config) if config else {}))),
              file=stream or sys.stderr, flush=True)
        return None


# -- setup ------------------------------------------------------------------------------------------------------


def cmd_setup(args, stream, clock):
    from baton_v12 import durable, mail
    from tools import instance, job_capture_command
    selector = args.instance or instance.own_selector()
    selector_path, owner, opened = job_capture_command._open(selector)
    document = instance.read(selector_path)
    _owned(document, "setup")
    recorded = document.get("team")
    if recorded and args.team and args.team != recorded:
        raise _refusal("this instance was installed for team " + recorded + ", so its mail is that team's; drop --team "
                       "(or name " + recorded + "). Nothing was changed.", _setup_exit(selector, "set up mail for team "
                                                                                     + recorded))
    team = recorded or args.team
    if not team:
        raise _refusal("this instance was installed without a team name; name the team its mail is for. Nothing was "
                       "changed.", _setup_exit(selector, "name the team", team="<team>"))
    if not _team_name(team):
        raise _refusal("invalid team name " + repr(team) + ": a team name follows the project-name rule. Nothing was "
                       "changed.", _setup_exit(selector, "name a valid team", team="<team>"))
    root = config_root()
    mailbox = os.path.realpath(args.mailbox or os.path.join(root, "mail", "mailboxes", team))
    registry = os.path.realpath(args.registry or os.path.join(root, "mail", "registry"))
    with opened as authority:
        project, _ = job_capture_command.select_project(authority, owner, args.project)
    try:
        earlier = configured(document["destination"])
    except mail.MailRefusal as failure:
        earlier = None
        print("replacing an unreadable mail configuration: " + str(failure), file=sys.stderr)
    if earlier is not None and (earlier["team"], earlier["mailbox"]) != (team, mailbox):
        raise _refusal("this instance's mail is set up for team " + earlier["team"] + " with the mailbox "
                       + earlier["mailbox"] + "; messages in it would be stranded by another. Keep it. Nothing was "
                       "changed.", _setup_exit(selector, "keep the configured mailbox", mailbox=earlier["mailbox"]))
    config = mail.config_document(team=team, registry=registry, mailbox=mailbox, project=project, team_name=_team_name)
    try:
        earlier_entry = registered(config, team)
    except mail.MailRefusal:
        earlier_entry = None
    if earlier_entry is not None and earlier_entry["mailbox"] != mailbox:
        raise _refusal("team " + team + " is registered with the mailbox " + earlier_entry["mailbox"] + " (by "
                       + earlier_entry["instance"] + "); one team has one mailbox. Use it. Nothing was changed.",
                       _setup_exit(selector, "use the registered mailbox", mailbox=earlier_entry["mailbox"]))
    try:
        mail.make_mailbox(mailbox)
        mail.make_private(registry)
        durable.make_directory(os.path.dirname(config_place(document["destination"])), 0o700)
        mail.write_document(config_place(document["destination"]), config)
        entry = register(document, config, clock=clock, take=True)
    except mail.MailRefusal as failure:
        _relayed(failure, _setup_exit(selector, "set up mail again once that is repaired"))
    print("mail is set up for team " + team + " (" + ("unchanged" if earlier == config else "configured") + ")",
          file=stream)
    print("  mailbox   " + mailbox, file=stream)
    print("  registry  " + registry_place(config, team) + " (instance " + entry["instance"] + ")", file=stream)
    print("  project   " + project, file=stream)
    print("Send a message: " + command_errors.shown(["mail", "send", "--instance", _shown(selector), "--to", "<team>",
                                                      "--subject", "<subject>", "--body-file", "<file>",
                                                      "--request-id", "<new-uuid>"]), file=stream)
    return 0


# -- send -------------------------------------------------------------------------------------------------------


def _again(args, selector, **changed):
    """The words of this `mail send` with `changed` operands (None drops one)."""
    given = dict(to=args.to, to_all=bool(getattr(args, "to_all", False)), subject=args.subject, body_file=args.body_file, body=args.body, reply_to=args.reply_to,
                 thread=args.thread, job=args.job, regarding=args.regarding, closes=args.closes,
                 reply_required=args.reply_required, request_id=args.request_id)
    given.update(changed)
    from baton_v12 import mail
    return mail.send_words(_shown(selector), **given)


def reply_exits(instance_shown, job, owed):
    """0C1 (owner 2026-12-25): the exact `mail send --reply-to` exit of each reply Job `job` owes (`mail.summary`'s
    `owed` entries), for `job decisions`; only that reply clears it."""
    from baton_v12 import mail
    return [_step("reply", mail.send_words(instance_shown, to=one["team"], subject="<subject>", body_file="<file>", job=job,
                                           reply_to=[one["message_id"]], request_id="<new-uuid>"),
                  "answer it: " + mail.owed_line(one)) for one in owed]


def _step(label, words, text):
    from baton_v12 import command_line
    return exits.exit(label, command_errors.installed_argv(words), text, command_line.fill_of(words) or None)


def _body(args, selector):
    from baton_v12 import mail
    if args.body_file is not None:
        try:
            with open(args.body_file, "rb") as reading:
                payload = reading.read(mail.MAX_BODY_BYTES + 1)
        except OSError as failure:
            raise _refusal("cannot read the body file " + args.body_file + " (" + (failure.strerror or type(failure).__name__)
                           + "). Nothing was sent.", _step("again", _again(args, selector, body_file="<file>"),
                                                           "send it with a readable body file")) from None
    elif args.body == "-":
        payload = sys.stdin.buffer.read(mail.MAX_BODY_BYTES + 1)
    else:
        payload = args.body.encode("utf-8", "surrogatepass")
    # THE BYTE LIMIT FIRST (review r1 C-e), by the one body limit (review r2 K): a longer body is refused with its split
    # advice before any decoding, so a valid long UTF-8 body read through a bounded buffer is never called undecodable.
    try:
        mail.check_body_size(len(payload), whole=args.body_file is None and args.body != "-")
    except mail.MailRefusal as failure:
        _relayed(failure, _split(args, selector))
    try:
        text = payload.decode("utf-8")
    except UnicodeError:
        raise _refusal("the body is not UTF-8 text. Nothing was sent.",
                       _step("again", _again(args, selector, body=None, body_file="<file>"), "send a UTF-8 body")) from None
    try:
        return mail.check_body(text)
    except mail.MailRefusal as failure:
        _relayed(failure, _split(args, selector))


def _split(args, selector):
    return _step("first", _again(args, selector, body=None, body_file="<first-part>", request_id="<new-uuid>"),
                 "send the first part; then each further part with --job and --thread naming the conversation")


def _regarding(values, args, selector):
    from baton_v12 import mail
    held = []
    for value in values:
        team, _, job = value.partition("/")
        held.append({"team": team, "job": job})
    try:
        return mail.check_regarding(held, _team_name)
    except mail.MailRefusal as failure:
        _relayed(failure, _step("again", _again(args, selector, regarding=["<team>/<job>"]),
                                "name each Job as TEAM/JOB, at most 8"))


def _target(config, team, args, selector):
    """The receiving team's registry entry, its mailbox proved a private maildir this build can write to."""
    from baton_v12 import mail
    try:
        entry = registered(config, team) if _team_name(team) else None
    except mail.MailRefusal as failure:
        _relayed(failure, _step("list", ["mail", "list", "--instance", _shown(selector)], "list the registered teams"))
    if entry is None:
        known = sorted(teams(config))
        raise _refusal("no team " + repr(team) + " is registered in " + config["registry"] + "; registered: "
                       + (", ".join(known) or "none") + ". The other team runs `mail setup` on its instance. Nothing "
                       "was sent.", *[_step("to", _again(args, selector, to=one), "send it to " + one) for one in known],
                       _step("list", ["mail", "list", "--instance", _shown(selector)], "list the registered teams"))
    missing = unread(entry, bool(getattr(args, "reply_required", False)))
    if missing == [mail.READS_KIND]:
        # 0C1: an older instance refuses the kind member; an FYI reaches it, and an upgrade registers the kind.
        raise _refusal("team " + team + " reads " + ", ".join(entry["reads"]) + ", not reply-required mail ("
                       + mail.READS_KIND + "); send it as FYI and ask for the answer in its body, or wait until its "
                       "instance runs a release that reads it (its serving manager registers that by itself). Nothing "
                       "was sent.", _step("fyi", _again(args, selector, reply_required=False), "send it as FYI"))
    if missing:
        raise _refusal("team " + team + " reads " + ", ".join(entry["reads"]) + ", not " + ", ".join(missing)
                       + "; its instance needs a release that reads it (its owner reruns `mail setup` after the "
                       "upgrade). Nothing was sent.", _step("list", ["mail", "list", "--instance", _shown(selector)],
                                                            "list the registered teams"))
    try:
        mail.check_mailbox(entry["mailbox"], (mail.NEW,))
    except mail.MailRefusal as failure:
        _relayed(mail.MailRefusal("team " + team + "'s registered mailbox is not usable: " + str(failure) + ". Its "
                                  "owner reruns `mail setup` on that instance. Nothing was sent."),
                 _step("again", _again(args, selector), "send it again once that is repaired"))
    return entry


def _conversation(authority, work_id, args, selector, request_id):
    """(thread_id, in_reply_to) for a new message of this request on Job `work_id` (or a new Job: None)."""
    from baton_v12 import mail
    from baton_v12.authority.identity import derived
    if work_id is None:
        return derived(request_id, "thread"), []
    discussion = authority.work_discussion(work_id)
    held = mail.records(discussion)
    names = {one["thread"] for one in discussion["threads"]}
    if args.reply_to:
        where = {}
        for name, rows in held.items():
            for row in rows:
                where.setdefault(row["message_id"], (name, row["team"]))
        missing = [one for one in args.reply_to if one not in where]
        if missing:
            raise _refusal("Job " + args.job + " holds no message " + ", ".join(missing) + "; --reply-to names "
                           "messages of its mail threads. Nothing was sent.",
                           _step("show", ["job", "status", args.job, "--instance", _shown(selector)], "see the Job"))
        threads = {where[one] for one in args.reply_to}
        if len(threads) != 1:
            raise _refusal("the replied messages belong to " + str(len(threads)) + " threads; one message answers "
                           "messages of one thread. Nothing was sent.",
                           _step("again", _again(args, selector, reply_to=["<message>"]), "answer one thread's messages"))
        (name, team), = threads
        if team != args.to:
            raise _refusal("the replied messages are " + team + "'s, not " + args.to + "'s. Nothing was sent.",
                           _step("to", _again(args, selector, to=team), "answer " + team))
        thread = name[len(mail.THREAD_PREFIX):]
        if args.thread is not None and args.thread != thread:
            raise _refusal("the replied messages are in thread " + thread + ", not " + args.thread + ". Nothing was "
                           "sent.", _step("again", _again(args, selector, thread=None), "drop --thread"))
        return thread, list(args.reply_to)
    if args.thread is not None:
        name = mail.THREAD_PREFIX + args.thread
        if name not in names:
            raise _refusal("Job " + args.job + " holds no thread " + name + ". Nothing was sent.",
                           _step("again", _again(args, selector, thread=None), "start a new thread on the Job"))
        others = {row["team"] for row in held.get(name, [])} - {args.to}
        if others:
            raise _refusal("thread " + args.thread + " is with " + ", ".join(sorted(others)) + ", not " + args.to
                           + ". Nothing was sent.", _step("to", _again(args, selector, to=sorted(others)[0]),
                                                          "write to " + sorted(others)[0]))
        return args.thread, []
    # Plan 2.2: with neither --reply-to nor --thread the thread is new, on this Job too.
    return derived(request_id, "thread"), []


def _captured_by(job, request_id):
    """Whether Job id `job` is the one `mail send` request `request_id` captures (`job create`'s rule): the same
    number under any Authority's prefix, so it still names that capture after a move."""
    from baton_v12.authority.identity import derived
    from tools import job_capture_command
    return type(job) is str and job.endswith(job_capture_command.work_number(derived(request_id, "capture")))


def _kept_envelope(kept, args, selector, authority, request_id, work_id, regarding, body, state, mailbox, message_id):
    """RULE 1 (copilot 2026-12-23): an interrupted send's identity is the envelope it kept (outgoing/ or sent/),
    not its request binding, which a move does not carry. A retry with no binding must reproduce that envelope's
    Job, thread, replies, receiver, subject, body, regarding and closing, each RESOLVED as a fresh send resolves it
    (`--job` omitted is "the Job this request captures", the thread a default derives). Any difference is refused
    naming the original values, before anything is bound or captured. Returns the kept envelope."""
    from baton_v12 import mail
    from baton_v12.authority.identity import derived
    try:
        earlier = mail.parse_envelope(kept, _team_name)
    except mail.MailRefusal as failure:
        raise _refusal("the copy of message " + message_id + " in " + str(state) + "/ of " + mailbox
                       + " is unreadable (" + str(failure) + "); it was left as it is, and nothing was bound. "
                       + _fresh(), _fresh_step(args, selector)) from None
    original_job = None if _captured_by(earlier["from"]["job"], request_id) else earlier["from"]["job"]
    differs = []
    if original_job != work_id:
        differs.append("--job (the original " + ("captured a new Job" if original_job is None else "names Job "
                       + original_job) + "; this command " + ("captures a new Job" if work_id is None else "names Job "
                       + work_id) + ")")
    if original_job == work_id:
        try:
            thread_id, in_reply_to = _conversation(authority, work_id, args, selector, request_id)
        except command_errors.CommandRefusal as refusal:
            differs.append("its conversation (the original thread " + earlier["thread_id"] + " answering "
                           + repr(earlier["in_reply_to"]) + "; this command is refused: " + str(refusal) + ")")
        else:
            for flag, was, now in (("--thread", earlier["thread_id"], thread_id),
                                   ("--reply-to", earlier["in_reply_to"], in_reply_to)):
                if was != now:
                    differs.append(flag + " (the original " + repr(was) + ", this command " + repr(now) + ")")
    for flag, was, now in (("--to", earlier["to"]["team"], args.to), ("--subject", earlier["subject"], args.subject),
                           ("--regarding", earlier["regarding"], [dict(one) for one in regarding]),
                           ("--closes", bool(earlier.get("closes")), bool(args.closes)),
                           ("--reply-required", bool(earlier.get(mail.KIND)), bool(args.reply_required))):
        if was != now:
            differs.append(flag + " (the original " + repr(was) + ", this command " + repr(now) + ")")
    if earlier["body"] != body:
        differs.append("the body (the original is " + str(len(earlier["body"].encode("utf-8"))) + " bytes, kept in "
                       + os.path.join(mailbox, str(state), mail.message_file(earlier["message_id"])) + ")")
    if differs:
        original = dict(to=earlier["to"]["team"], subject=earlier["subject"], job=original_job,
                        # A default thread is named by omitting --thread (09N r3 EDGE: it may not exist yet).
                        thread=None if original_job is None or earlier["thread_id"] == derived(request_id, "thread")
                        else earlier["thread_id"],
                        reply_to=list(earlier["in_reply_to"]), closes=bool(earlier.get("closes")),
                        reply_required=bool(earlier.get(mail.KIND)),
                        regarding=[one["team"] + "/" + one["job"] for one in earlier["regarding"]])
        if earlier["body"] != body:
            original.update(body=None, body_file="<file-with-the-original-body>")
        raise _refusal("request " + request_id + " already composed message " + earlier["message_id"] + " (kept in "
                       + str(state) + "/ of " + mailbox + "), and this command differs from it: " + "; ".join(differs)
                       + ". Nothing was bound, captured or recorded. Repeat it with the original values, or " + _fresh(),
                       _step("original", _again(args, selector, **original), "repeat the original message"),
                       _fresh_step(args, selector))
    return earlier


def _fresh():
    from tools import owner_request
    return owner_request.FRESH + "."


def _fresh_step(args, selector):
    return _step("again", _again(args, selector, request_id="<new-uuid>"), "send it under a fresh id")


def _other_bytes(args, selector, message_id, state, mailbox):
    return _refusal("the copy of message " + message_id + " in " + str(state) + "/ of " + mailbox + " holds other bytes "
                    "than this request composes; it was left as it is. " + _fresh(), _fresh_step(args, selector))


def _closed(args, selector, said):
    return _refusal("Job " + args.job + " is closed, and a closed Job never takes mail; send it as a new conversation. "
                    + said, _step("new", _again(args, selector, job=None, thread=None, reply_to=[],
                                                request_id="<new-uuid>"), "start a new conversation Job"))


def _operands(args, selector):
    """THE CHECKS OF `mail send`'s operands, before anything is read or written: the request id, the body, the
    subject, the replies, the thread, regarding and the kind. Returns (body, regarding)."""
    from uuid import UUID
    from baton_v12 import command_line, mail
    try:
        UUID(args.request_id)
    except ValueError:
        raise _refusal(command_line.operand("--request-id", args.request_id) + " is not a UUID (" + command_errors.REQUEST_ID_HELP + ")",
                       _step("again", _again(args, selector, request_id="<new-uuid>"), "send it under a fresh id")) from None
    body = _body(args, selector)
    def thread(value):
        if value is not None and not mail.is_uuid(value):
            raise mail.MailRefusal(command_line.operand("--thread", value) + " is not a thread id (a lowercase UUIDv4)")
    # Each operand's refusal carries the command with THAT operand left to fill, never the refused command as is.
    for check, value, blank in ((mail.check_subject, args.subject, dict(subject="<subject>")),
                                (mail.check_replies, args.reply_to, dict(reply_to=["<message>"])),
                                (thread, args.thread, dict(thread="<thread>"))):
        try:
            check(value)
        except mail.MailRefusal as failure:
            _relayed(mail.MailRefusal(str(failure) + ". Nothing was sent."),
                     _step("again", _again(args, selector, **blank), "send it once the operand is fixed"))
    regarding = _regarding(args.regarding, args, selector)
    if args.closes and args.reply_required:
        # 0C1 (owner 2026-12-25): a closing message asks nothing.
        raise _refusal(mail.CLOSING_ASKS_NOTHING + ": drop one. Nothing was sent.",
                       _step("closes", _again(args, selector, reply_required=False), "close the thread (FYI)"),
                       _step("ask", _again(args, selector, closes=False), "ask for a reply and keep the thread open"))
    return body, regarding


def _recorded_out(authority, message, args, selector):
    """(Job, post body) of `message`'s `out` post when it is already recorded (`mail.recorded`), None when not; a
    post of other content under its id refuses with the fresh-id exit."""
    from baton_v12 import mail
    from tools import owner_request
    found = mail.recorded(authority, message["thread_id"], message["message_id"], "out")
    if found is not None and found[1] != mail.post_text(message, "out"):
        raise _refusal("message " + message["message_id"] + " is recorded on Job " + found[0] + " with other content "
                       "than this request composes. " + owner_request.FRESH + ".", _fresh_step(args, selector))
    return found


def _post_out(authority, owner, work, message, request_id, *parts):
    """THE ONE RECORDING of a sent message, inside its request's recording act: open its `mail-<thread>` on Job
    `work` when absent, then post it as `out`; each operation id derived from the request (and `parts`, a broadcast's
    receiving team)."""
    from baton_v12 import mail
    from baton_v12.authority.identity import derived
    name = mail.thread_name(message["thread_id"])
    if name not in {one["thread"] for one in authority.work_discussion(work)["threads"]}:
        authority.open_work_thread(owner, work=work, thread=name, operation_id=derived(request_id, "thread", *parts))
    return authority.post_work_discussion(owner, work=work, thread=name, body=mail.post_text(message, "out"),
                                          operation_id=derived(request_id, "post", *parts))


def _sender(selector):
    """THE SENDER'S PREAMBLE of every `mail send` (one message or a broadcast): (owner, the opened Authority, this
    instance's mail configuration), the instance owning its team's mail now and this team's mailbox proved a private
    maildir, refused with its setup exit otherwise. Nothing is read or written beyond that."""
    from baton_v12 import mail
    from tools import instance, job_capture_command
    selector_path, owner, opened = job_capture_command._open(selector)
    config = _configured(selector, instance.read(selector_path))
    try:
        mail.check_mailbox(config["mailbox"], mail.DIRECTORIES)
    except mail.MailRefusal as failure:
        _relayed(failure, _setup_exit(selector, "repair this team's mailbox"))
    return owner, opened, config


def _request(args, body, regarding, **only):
    """THE ONE REQUEST (05Q) of a `mail send`: its id bound to the operands every send has -- subject, body digest,
    regarding and (0C1, only when asked, so a request an earlier build bound replays unchanged) the kind -- and
    `only`, those of one message (receiver, Job, thread, replies, closing) or of a broadcast (`to_all`)."""
    return dict(request_id=args.request_id, verb=VERB, flags=FLAGS, arguments=dict(
        subject=args.subject, body_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        regarding=[one["team"] + "/" + one["job"] for one in regarding], **only,
        **({"reply_required": True} if args.reply_required else {})))


def _recorded(authority, owner, args, selector, mailbox, message, held, *, work_id, capture, closed, parts=()):
    """THE DELIVERY SEQUENCE, steps 1 and 2, of one composed `message` (one send, or one broadcast copy; `parts` the
    copy's team): this team's kept copy (`held`, `mail.held`) must be its bytes; 1. PERSIST it in outgoing/ unless it
    is already sent; 2. RECORD the `out` post in ONE Authority transaction (its own request, derived from the send's
    and `parts`), in which Job `work_id` is proved still open (an interrupted send never posts after the close; a
    closed one discards this team's copy and raises `closed()`), or the Job is captured (`capture()`, `work_id`
    None). A message already recorded (by an earlier run, or exported with its Job and loaded here) is found by its
    record and never recorded twice (092 M2). Returns the Job holding the post (review 09N r1 EDGE: a capture on
    another Authority after a move has its own id, whatever the envelope names)."""
    from baton_v12 import mail
    from baton_v12.authority import Refusal
    from baton_v12.authority.identity import derived
    from tools import owner_request
    request_id, message_id = args.request_id, message["message_id"]
    payload, name = mail.canonical(message), mail.thread_name(message["thread_id"])
    state, kept = held
    if kept is not None and kept != payload:
        raise _other_bytes(args, selector, message_id, state, mailbox)
    if state != mail.SENT:
        try:
            mail.persist_outgoing(mailbox, message_id, payload)
        except (mail.MailRefusal, OSError) as failure:
            # Review r2 EDGE 2: the request id is bound by now. Review r3 EDGE (092 M2): what was recorded is read
            # from the records, so a retry of a message an earlier run recorded never says "nothing was recorded".
            found = mail.recorded(authority, message["thread_id"], message_id, "out")
            done = ("it is recorded on Job " + (authority.work_display_id(found[0]) or found[0]) + " (" + found[0]
                    + ", thread " + name + "), and its publication is not confirmed") if found else (
                    "nothing was recorded or published")
            _relayed(mail.MailRefusal(str(failure) + ". Request " + request_id + " is bound to this message; " + done
                                      + "; rerun this same command (the same request id) once that is repaired"),
                     _step("again", _again(args, selector), "send it again once that is repaired"))
    found = _recorded_out(authority, message, args, selector)
    if found is not None:
        return found[0]

    def act():
        job = work_id
        if job is None:
            job = capture()
        elif authority.project_work(job)["status"] == "closed":
            raise Refusal("Job " + job + " is closed")
        return _post_out(authority, owner, job, message, request_id, *parts)
    try:
        _, _, recorded_on = owner_request.bound(authority, owner, request_id=derived(request_id, "record", *parts),
                                                verb=RECORD_VERB, flags=RECORD_FLAGS,
                                                arguments=dict(message_id=message_id, job=work_id, thread=name), act=act)
    except Refusal:
        if work_id is None or authority.project_work(work_id)["status"] != "closed":
            raise
        mail.discard_outgoing(mailbox, message_id)
        raise closed() from None
    return (recorded_on or {}).get("work_id") or message["from"]["job"]


def _published(target, mailbox, message, state):
    """THE DELIVERY SEQUENCE, step 3, of one recorded `message`: PUBLISH it ONCE into the receiver's new/ (`target`, its
    registry entry), then move this team's copy to sent/; nothing when it is already sent. (published now, None), or
    (whether it was published, what is not confirmed): a failed publication is "publication not confirmed", a failed
    move after it says the receiver holds it."""
    from baton_v12 import mail
    if state == mail.SENT:
        return False, None
    message_id = message["message_id"]
    try:
        published = mail.publish(target["mailbox"], message_id, mail.canonical(message))
    except (mail.MailRefusal, OSError) as failure:
        return False, ("kept in " + os.path.join(mailbox, mail.OUTGOING) + ": publication not confirmed ("
                       + str(failure) + ")")
    try:
        mail.settle_sent(mailbox, message_id)
    except (mail.MailRefusal, OSError) as failure:
        # The move may have happened before its directory sync failed: where this team's copy is now is not claimed.
        return published, ("publication not confirmed: it is in team " + message["to"]["team"] + "'s new/, but the "
                           "move of this team's copy from outgoing/ to sent/ is not confirmed (" + str(failure) + ")")
    return published, None


def _kept_line(message, job, shown_job, said):
    """The words of a recorded message whose step 3 did not complete (`_published`'s `said`)."""
    from baton_v12 import mail
    return ("message " + message["message_id"] + " is recorded on Job " + shown_job + " (" + job + ", thread "
            + mail.thread_name(message["thread_id"]) + "); " + said)


def cmd_send(args, stream, clock):
    from baton_v12 import mail
    from baton_v12.authority.identity import derived
    from tools import instance, job_capture_command, owner_request
    if args.to_all:
        return cmd_broadcast(args, stream, clock)
    selector = args.instance or instance.own_selector()
    request_id = args.request_id
    body, regarding = _operands(args, selector)
    if (args.thread is not None or args.reply_to) and args.job is None:
        raise _refusal("--thread and --reply-to continue a conversation, so they name the Job holding it with --job. "
                       "Nothing was sent.", _step("job", _again(args, selector, job="<job>"), "name the conversation Job"))
    owner, opened, config = _sender(selector)
    target = _target(config, args.to, args, selector)
    mailbox = config["mailbox"]
    message_id = derived(request_id, "mail")
    with opened as authority:
        work_id = authority.resolve_work(args.job) if args.job is not None else None
        request = _request(args, body, regarding, to=args.to, reply_to=list(args.reply_to), thread=args.thread,
                           job=work_id, closes=bool(args.closes))
        binding = owner_request.matched(authority, owner, **request)
        sender_job = work_id or job_capture_command._work_of(authority, derived(request_id, "capture"))

        def composed(created_at, thread_id, in_reply_to):
            return mail.envelope(message_id=message_id, thread_id=thread_id, in_reply_to=in_reply_to,
                                 sender=config["team"], sender_job=sender_job, receiver=args.to, subject=args.subject,
                                 regarding=regarding, closes=args.closes, created_at=created_at, body=body,
                                 team_name=_team_name, reply_required=args.reply_required)
        captured = work_id is None
        state, kept = mail.held(mailbox, message_id)
        earlier = None
        if binding is None and kept is not None:
            # RULE 1: A MOVE KEEPS THE MESSAGE, NOT THE BINDING. The kept envelope is this request's identity: every
            # operand is compared with it before anything is bound or captured, and its composed facts (time,
            # thread, replies, the capturing Job's id) are reused.
            earlier = _kept_envelope(kept, args, selector, authority, request_id, work_id, regarding, body, state,
                                     mailbox, message_id)
            if captured:
                sender_job = earlier["from"]["job"]
        if binding is None:
            # THE COMPLETE INTENT IS BOUND FIRST (review r1 #9): the request id is bound to every operand of this
            # command with what it composed (time, thread, replies) before any file or post, so a rerun with any
            # other operand is refused by the one request rule and never publishes an earlier answer.
            if work_id is not None and authority.project_work(work_id)["status"] == "closed":
                raise _closed(args, selector, "Nothing was sent.")
            if earlier is not None:
                if mail.canonical(composed(earlier["created_at"], earlier["thread_id"], earlier["in_reply_to"])) != kept:
                    raise _other_bytes(args, selector, message_id, state, mailbox)
                thread_id, in_reply_to, created_at = earlier["thread_id"], earlier["in_reply_to"], earlier["created_at"]
            else:
                thread_id, in_reply_to = _conversation(authority, work_id, args, selector, request_id)
                created_at = clock()
            # The sender Job id is bound too (09N r3 #9): after a move it is the kept envelope's, so every later exact
            # retry composes the same bytes rather than recomputing it from this Authority's prefix.
            attached = dict(created_at=created_at, thread_id=thread_id, in_reply_to=in_reply_to, sender_job=sender_job)
            if captured:
                # Review r2 EDGE 3: the project the new Job is captured in is bound with the intent, so a retry after
                # `mail setup --project` changed captures it where the first run chose, never in another project.
                attached["project"], attached["source"] = job_capture_command.select_project(authority, owner,
                                                                                              config["project"])
            binding, _, _ = owner_request.bound(authority, owner, **request, attached=attached)
        facts = binding.get("attached") or {}
        sender_job = facts.get("sender_job") or sender_job
        message = composed(facts["created_at"], facts["thread_id"], facts["in_reply_to"])
        name = mail.thread_name(message["thread_id"])
        job = _recorded(authority, owner, args, selector, mailbox, message, (state, kept), work_id=work_id,
                        capture=lambda: authority.capture_work(
                            owner, project_uuid=facts["project"], source=facts["source"], display_name=args.subject,
                            objective=mail.objective(message), labels=mail.LABELS,
                            operation_id=derived(request_id, "capture"))["work_id"],
                        closed=lambda: _closed(args, selector, "It closed before this message was recorded: nothing "
                                               "was recorded or published, and this team's copy was removed from outgoing/."))
        shown_job = authority.work_display_id(job) or job
    published, said = _published(target, mailbox, message, state)
    if said is not None:
        raise _refusal(_kept_line(message, job, shown_job, said) + ". Rerun this command; the same request id "
                       "publishes the same bytes.",
                       _step("again", _again(args, selector), "rerun it: the same request id publishes the same bytes"))
    print(("sent" if published else "already sent") + " message " + message_id + " to " + args.to + " in thread "
          + message["thread_id"] + ", recorded on " + ("new parked Job " if captured else "Job ") + shown_job + " ("
          + job + ")" + (" labelled mail, later" if captured else ""), file=stream)
    print("Replies come back to Job " + shown_job + " in its thread " + name + ".", file=stream)
    now = clock()
    why = away(config, target, now)
    if why:
        # 0G9 (owner 2026-12-27): nobody waits on a team that cannot receive without being told; review r2 EDGE: a
        # rerun of a message the team took before it went away says its receipt instead.
        held = mail.receipt(target["mailbox"], message_id)
        print("team " + args.to + " is AWAY: " + why + ("; the message waits in its mailbox until it is received"
                                                        if held == mail.NOT_RECEIVED else "; this message: " + held), file=stream)
    # 0F8: whether to expect a reply soon or ask elsewhere: when the team last read its mail.
    print("team " + args.to + " " + presence(target, now), file=stream)
    # 0C1: the kind the sender chose, said plainly.
    print(mail.kind(message) + (": a reply from team " + args.to + " is asked; this message waits until one answers it"
                                if message.get(mail.KIND) else ": no reply is asked (send with --reply-required to ask for one)"), file=stream)
    return 0


# -- broadcast (089) --------------------------------------------------------------------------------------------


def cmd_broadcast(args, stream, clock):
    """089 (owner 2026-12-20, 2026-12-25, 2026-12-27): `mail send --to-all`, the same message to EVERY other team in
    the shared registry, built on team mail. Its identity is this team's broadcast record (`mail.keep_broadcast`),
    written once before anything is bound: the request, the instant, the conversation Job and the roster of receiving
    teams as the registry held them, each with its copy's message and thread. The request id is then bound in the
    Authority transaction that captures the broadcast's ONE conversation Job (parked, labelled mail and later). Each
    team's copy -- its own message in its own thread on that Job -- goes through the one delivery sequence of `mail
    send` (`_target`, `_recorded`, `_published`), so each team's replies come back to its thread there and each
    receiver records it on a Job of its own. A team that cannot be delivered is named with the reason and its exit
    while every other team is still delivered. A rerun under the same request id -- after a move too, where the record
    and the copies travel but the binding does not -- composes the same bytes, delivers only what is not delivered yet,
    to the recorded teams and no other, and prints the same receipt."""
    from baton_v12 import mail
    from baton_v12.authority.identity import derived
    from tools import instance, job_capture_command, owner_request
    selector = args.instance or instance.own_selector()
    given = [flag for flag, value in (("--job", args.job), ("--thread", args.thread), ("--reply-to", args.reply_to),
                                      ("--closes", args.closes)) if value]
    if given:
        raise _refusal("--to-all starts one new conversation with each registered team, so it continues no Job, thread "
                       "or message and closes nothing; drop " + ", ".join(given) + ". Nothing was sent.",
                       _step("again", _again(args, selector, job=None, thread=None, reply_to=[], closes=False),
                             "broadcast it as a new conversation"))
    body, regarding = _operands(args, selector)
    request_id = args.request_id
    owner, opened, config = _sender(selector)
    mailbox = config["mailbox"]
    request = _request(args, body, regarding, to_all=True)
    capture = derived(request_id, "capture")
    pending, refused = [], {}
    with opened as authority:
        binding = owner_request.matched(authority, owner, **request)
        record = _broadcast_record(authority, config, args, selector, request, regarding, clock, bound=binding is not None)
        copies = [(one["team"], mail.envelope(
            message_id=one["message_id"], thread_id=one["thread_id"], in_reply_to=[], sender=config["team"],
            sender_job=record["job"], receiver=one["team"], subject=args.subject, regarding=regarding, closes=False,
            created_at=record["created_at"], body=body, team_name=_team_name, reply_required=args.reply_required))
            for one in record["teams"]]
        if binding is None:
            # The record's Job, when this Authority holds it (`job load` keeps a Job's id, so after a move the
            # exported Job is found even when no copy was recorded on it), is the conversation Job; else it is captured
            # with the binding, in one transaction.
            work = _held_work(authority, record["job"])
            project, source = job_capture_command.select_project(authority, owner, config["project"])
            binding, _, _ = owner_request.bound(
                authority, owner, **request, attached=dict(broadcast_id=record["broadcast_id"], work=work),
                act=None if work is not None else lambda: authority.capture_work(
                    owner, project_uuid=project, source=source, display_name=args.subject,
                    objective=mail.objective(copies[0][1], mail.TO_ALL), labels=mail.LABELS, operation_id=capture))
        work = (binding.get("attached") or {}).get("work") or job_capture_command._work_of(authority, capture)
        shown_job = authority.work_display_id(work) or work
        for team, message in copies:
            held = mail.held(mailbox, message["message_id"])
            try:
                # A copy already sent is never checked against its team's mailbox again: it is delivered.
                target = _target(config, team, args, selector) if held[0] != mail.SENT else None
                _recorded(authority, owner, args, selector, mailbox, message, held, work_id=work, capture=None,
                          closed=lambda team=team: _closed_broadcast(args, selector, team, shown_job), parts=(team,))
                pending.append((team, message, held[0], target))
            except command_errors.CommandRefusal as failure:
                # Its own exits only where rerunning cannot help (the Job closed); else the rerun below.
                refused[team] = (str(failure), exits.carried(failure) if getattr(failure, "alone", False) else None)
    # 0F8: each team's presence (its AWAY notice, when it last read its mail) from its registry entry, also for a copy
    # a rerun replays without one, so the same request prints the same receipt.
    known, now = teams(config), clock()
    for team, message, state, target in pending:
        _, said = _published(target, mailbox, message, state)
        if said is not None:
            refused[team] = (_kept_line(message, work, shown_job, said), None)
            continue
        entry = target if target is not None else known.get(team)
        why = away(config, entry, now) if entry is not None else None
        facts = (["is AWAY: " + why] if why else []) + ([presence(entry, now)] if entry is not None else [])
        print("delivered message " + message["message_id"] + " to " + team + " in thread " + message["thread_id"]
              + (" (team " + team + " " + "; ".join(facts) + ")" if facts else ""), file=stream)
    roster = record["teams"]
    print("Broadcast from team " + config["team"] + " to " + str(len(roster)) + " team(s): "
          + str(len(roster) - len(refused)) + " delivered, recorded on Job " + shown_job + " (" + work + ") "
          "labelled mail, later.", file=stream)
    print("Replies come back to Job " + shown_job + ", each team's in its own thread.", file=stream)
    print((mail.REPLY_NEEDED if args.reply_required else mail.FYI) + (": a reply from each team is asked; each copy waits "
          "until its team answers it" if args.reply_required else ": no reply is asked (send with --reply-required to "
          "ask for one)"), file=stream)
    if refused:
        stream.flush()
        again = sorted(team for team in refused if refused[team][1] is None)
        raise _refusal(str(len(refused)) + " of " + str(len(roster)) + " team(s) are not confirmed delivered: "
                       + "; ".join("team " + team + ": " + refused[team][0] for team in sorted(refused)) + ". Every "
                       "other team was delivered. " + ("Rerun this same command (the same request id) once that is "
                       "repaired: it delivers to team " + ", ".join(again) + " and to no other. " if again else "")
                       + ("Send it to team " + ", ".join(sorted(set(refused) - set(again))) + " alone (its exit): "
                       "the broadcast's Job is closed. " if set(refused) - set(again) else ""),
                       *[one for team in sorted(refused) for one in (refused[team][1] or [
                           _step("again", _again(args, selector), "deliver it to team " + team + " once that is "
                                 "repaired (the teams already delivered get nothing new)")])])
    return 0


def _broadcast_record(authority, config, args, selector, request, regarding, clock, *, bound):
    """089: this request's broadcast record: the one this team keeps (an earlier run's, here or before a move), proved
    to be this request's, else a new one -- the roster every other team the registry names now, the instant now, the
    Job the capture will make -- kept before anything is bound. A registry that cannot be listed, or that names no
    other team, or more than one record can name (`contracts.canonical.MAX_MEMBERS`; copilot 2026-12-27: a host has a
    handful of teams), refuses: nothing is kept or sent. A request already `bound` without its record (a mailbox
    restored without it) refuses too: its roster is never composed again from today's registry."""
    from baton_v12 import mail
    from baton_v12.authority.identity import derived
    from tools import job_capture_command
    mailbox, request_id = config["mailbox"], args.request_id
    def composed(created_at, teams, job):
        return mail.broadcast_record(request_id=request_id, team=config["team"], job=job, subject=args.subject,
                                     body_sha256=request["arguments"]["body_sha256"], regarding=regarding,
                                     created_at=created_at, teams=teams, team_name=_team_name,
                                     reply_required=args.reply_required)
    try:
        kept = mail.read_broadcast(mailbox, derived(request_id, "broadcast"), _team_name)
    except mail.MailRefusal as failure:
        raise _refusal("this team's record of broadcast " + request_id + " is unreadable (" + str(failure) + "); it "
                       "was left as it is. " + _fresh(), _fresh_step(args, selector)) from None
    if kept is not None:
        if composed(kept["created_at"], [one["team"] for one in kept["teams"]], kept["job"]) != kept:
            raise _refusal("request " + request_id + " already composed broadcast \"" + kept["subject"] + "\" (kept in "
                           + os.path.join(mailbox, mail.BROADCASTS) + "), and this command differs from it (subject, "
                           "body, --regarding or --reply-required). Nothing was sent. Repeat it with the original "
                           "values, or " + _fresh(), _fresh_step(args, selector))
        return kept
    if bound:
        raise _refusal("request " + request_id + " is bound to a broadcast, but this team's record of it is missing from "
                       + os.path.join(mailbox, mail.BROADCASTS) + ", so whom it went to is not known and nothing more "
                       "is sent under it. Nothing was sent. See what each team was sent, then " + _fresh(),
                       _step("list", ["mail", "list", "--instance", _shown(selector)], "list the messages sent"),
                       _fresh_step(args, selector))
    try:
        entries, unreadable = registry(config)
    except mail.MailRefusal as failure:
        _relayed(mail.MailRefusal(str(failure) + ". Nothing was sent."),
                 _step("list", ["mail", "list", "--instance", _shown(selector)], "list the registered teams"))
    receivers = sorted((set(entries) | set(unreadable)) - {config["team"]})
    if not receivers:
        raise _refusal("no other team is registered in " + config["registry"] + ", so a broadcast reaches nobody. "
                       "Another team runs `mail setup` on its instance. Nothing was sent.",
                       _step("list", ["mail", "list", "--instance", _shown(selector)], "list the registered teams"))
    from baton_v12.contracts.canonical import MAX_MEMBERS
    if len(receivers) > MAX_MEMBERS:
        raise _refusal(str(len(receivers)) + " other teams are registered in " + config["registry"] + ", more than the "
                       + str(MAX_MEMBERS) + " one broadcast record can name, so --to-all is refused. Nothing was "
                       "sent. Send it to the teams individually.",
                       _step("to", _again(args, selector, to_all=False, to="<team>", request_id="<new-uuid>"),
                             "send it to one team (repeat for each)"),
                       _step("list", ["mail", "list", "--instance", _shown(selector)], "list the registered teams"))
    try:
        return mail.keep_broadcast(mailbox, composed(clock(), receivers, job_capture_command._work_of(
            authority, derived(request_id, "capture"))), _team_name)
    except (mail.MailRefusal, OSError) as failure:
        _relayed(mail.MailRefusal(str(failure) + ". Nothing was sent."), _setup_exit(selector, "repair this team's mailbox"))


def _held_work(authority, work_id):
    """`work_id` when this Authority holds that Job, else None."""
    from baton_v12.authority import Refusal
    try:
        authority.project_work(work_id)
    except Refusal:
        return None
    return work_id


def _closed_broadcast(args, selector, team, shown_job):
    """089: a broadcast's Job closed before team `team`'s copy was recorded: nothing more is recorded on it; the exit
    sends the message to that team alone as a new conversation."""
    refusal = _refusal("the broadcast's Job " + shown_job + " is closed, and a closed Job never takes mail: nothing was "
                       "recorded or published for team " + team + ", and this team's copy was removed from outgoing/",
                       _step("to-" + team, _again(args, selector, to_all=False, to=team, request_id="<new-uuid>"),
                             "send it to team " + team + " alone, as a new conversation"))
    refusal.alone = True
    return refusal


# -- receive ----------------------------------------------------------------------------------------------------


def cmd_receive(args, stream, clock):
    """`mail receive`: the serving manager's intake run by hand (with the stack stopped, or beside it: one mailbox lock
    serialises the two). Each message is said with where it was recorded; one left in new/ says why. 0BG: each
    message it lists on a Job is then read for this team (`mail_intake.mark_listed`); the manager's reads nothing."""
    from tools import instance, mail_intake
    selector = args.instance or instance.own_selector()
    results = mail_intake.run(selector, clock=clock, outgoing_age=0)
    return said_received(selector, results, stream, then=lambda: mail_intake.mark_listed(selector, results))


def said_received(selector, results, stream, then=None):
    """`mail receive`'s words for intake `results` (`mail_intake.run`): each item with its state; refused, naming the
    rerun, when an item was left where it is. 0 otherwise. `then` runs once the words are written and flushed, before
    any refusal (0BG: `mail receive` reads what it wrote out; a failed write raises first and reads nothing)."""
    from baton_v12 import mail
    from tools import instance, mail_intake
    kept = 0
    # 0C1: each message received is followed by its head, which opens with its kind (`mail.head`).
    heads = dict(mail_intake.listed(selector, results))
    for kind, message_id, state, said in results:
        kept += state in ("kept",)
        print(("message " if kind != "registry" else "team ") + message_id + "  " + state + "  " + said, file=stream)
        if kind == "in" and message_id in heads:
            for line in mail.head(heads[message_id], mail.header(heads[message_id])).split("\n"):
                print("    " + line, file=stream)
    if not results:
        print("no message waits for team " + _configured(selector, instance.read(instance.selector_path(selector)))["team"],
              file=stream)
    stream.flush()
    if then is not None:
        then()
    if kept:
        raise _refusal(str(kept) + " item(s) were left where they are, each with its reason above; repair that and "
                       "receive again. Everything else was recorded.",
                       _step("again", ["mail", "receive", "--instance", _shown(selector)], "receive again"))
    return 0


# -- list and show ----------------------------------------------------------------------------------------------


def _messages(mailbox):
    from baton_v12 import mail
    held = []
    for directory in (mail.OUTGOING, mail.SENT):
        for message_id in mail.entries(mailbox, directory):
            held.append((directory, message_id))
    return held


def cmd_list(args, stream, clock):
    from baton_v12 import mail
    from tools import instance
    selector = args.instance or instance.own_selector()
    document = instance.read(instance.selector_path(selector))
    config = _configured(selector, document)
    print("team " + config["team"] + "  mailbox " + config["mailbox"], file=stream)
    print("Registered teams (" + config["registry"] + "):", file=stream)
    now = clock()
    for name, entry in teams(config).items():
        why = away(config, entry, now)
        # 0F8: each team's presence: its AWAY notice, then when it last read its mail.
        print("  " + name + ("  AWAY: " + why if why else "") + "  " + presence(entry, now) + "  mailbox " + entry["mailbox"]
              + "  instance " + entry["instance"] + "  seen " + entry["seen_at"] + "  reads " + ",".join(entry["reads"]), file=stream)
    print("Messages sent:", file=stream)
    try:
        rows = _messages(config["mailbox"])
    except mail.MailRefusal as failure:
        _relayed(failure, _setup_exit(selector, "repair this team's mailbox"))
    for directory, message_id in rows:
        payload = mail.read_file(os.path.join(config["mailbox"], directory, mail.message_file(message_id)),
                                 mail.MAX_ENVELOPE_BYTES)
        try:
            one = mail.parse_envelope(payload or b"", _team_name)
            said = "to " + one["to"]["team"] + "  thread " + one["thread_id"] + "  " + mail.kind(one) + "  " + one["subject"]
            # 0G9: "sent" is published; whether the receiver took it is its receipt.
            state = mail.SENDER_STATE[directory] + (", " + receipt_of(config, one["to"]["team"], message_id)
                                                    if directory == mail.SENT else "")
        except mail.MailRefusal as failure:
            said, state = "unreadable: " + str(failure), mail.SENDER_STATE[directory]
        print("  " + message_id + "  " + state + "  " + said, file=stream)
    if not rows:
        print("  none", file=stream)
    # 089: each broadcast (`mail send --to-all`) from its record, with each recorded team's delivery.
    found = _broadcasts(config["mailbox"], selector)
    if found:
        print("Broadcasts sent:", file=stream)
    for broadcast_id, one in found:
        if not isinstance(one, dict):
            print("  " + broadcast_id + "  unreadable: " + str(one), file=stream)
            continue
        print("  " + broadcast_id + "  " + one["subject"] + "  on Job " + one["job"] + "  " + one["created_at"] + "  "
              + mail.kind(one) + "  to " + str(len(one["teams"])) + " teams", file=stream)
        for copy in _delivery(config, one):
            print("    " + copy["team"] + "  " + copy["message_id"] + "  " + copy["state"]
                  + (", " + copy["receipt"] if "receipt" in copy else ""), file=stream)
    return 0


def _delivery(config, record):
    """089 `mail.delivery` of broadcast `record`, each copy sent with its receipt (0G9, `receipt_of`)."""
    from baton_v12 import mail
    return [dict(one, receipt=receipt_of(config, one["team"], one["message_id"])) if one["state"] == mail.SENDER_STATE[mail.SENT]
            else one for one in mail.delivery(config["mailbox"], record)]


def _broadcasts(mailbox, selector):
    """089: this team's broadcast records (`mail.broadcasts`), a mailbox that cannot be read refused with its repair."""
    from baton_v12 import mail
    try:
        return mail.broadcasts(mailbox, _team_name)
    except mail.MailRefusal as failure:
        _relayed(failure, _setup_exit(selector, "repair this team's mailbox"))


def cmd_show(args, stream, clock):
    from baton_v12 import mail
    from tools import instance
    selector = args.instance or instance.own_selector()
    document = instance.read(instance.selector_path(selector))
    if (args.message is None) == (args.job is None):
        raise _refusal("show names one message (MSG) or one Job (--job J), not " + ("both" if args.job else "neither") + ".",
                       _step("list", ["mail", "list", "--instance", _shown(selector)], "list the messages sent"),
                       _step("job", ["mail", "show", "--instance", _shown(selector), "--job", "<job>"], "show a Job's conversation"))
    if args.job is not None:
        code = _show_job(args, selector, stream)
        record_read(document, clock)                    # 0F8: reading the mail is this team's presence
        return code
    config = _configured(selector, document)
    if not mail.is_uuid(args.message):
        raise _refusal(repr(args.message) + " is not a message id (a lowercase UUIDv4); list them.",
                       _step("list", ["mail", "list", "--instance", _shown(selector)], "list the messages"))
    directory, payload = mail.held(config["mailbox"], args.message)
    if payload is None:
        raise _refusal("this team sent no message " + args.message + "; list them.",
                       _step("list", ["mail", "list", "--instance", _shown(selector)], "list the messages"))
    envelope = mail.parse_envelope(payload, _team_name)
    # 089: a broadcast's copy is shown with the broadcast: every team's copy and whether its publication is confirmed.
    found = [dict(one, teams=_delivery(config, one)) for _, one in _broadcasts(config["mailbox"], selector)
             if isinstance(one, dict) and args.message in {copy["message_id"] for copy in one["teams"]}]
    # 0G9: a sent message's receipt: received by the other team, or not yet (and why, when it is AWAY).
    receipt = {"receipt": receipt_of(config, envelope["to"]["team"], args.message)} if directory == mail.SENT else {}
    code = command_errors.say({"message_id": args.message, "kind": mail.kind(envelope), "state": mail.SENDER_STATE[directory], **receipt,
                               "file": os.path.join(config["mailbox"], directory, mail.message_file(args.message)),
                               "envelope": envelope, **({"broadcast": found[0]} if found else {})},
                              stream=stream, ensure_ascii=False)
    # 0F8 (review r1 EDGE): written out first; a read whose output failed is no read.
    stream.flush()
    record_read(document, clock)
    return code


def _show_job(args, selector, stream):
    """092 M4: `mail show --job J`: the Job's whole mail conversation (`mail.threads` over its discussion), each
    message whole with its record, as it stood when shown. 0BG (owner 2026-12-25): like an email client, showing
    them reads them: every incoming message it displays that was new is then marked read for this team
    (`mail.mark_read`); nothing else changes."""
    from baton_v12 import mail
    from baton_v12.authority import Refusal
    from tools import job_capture_command
    _, owner, opened = job_capture_command._open(selector)
    with opened as authority:
        try:
            work_id = authority.resolve_work(args.job)
        except Refusal as failure:
            raise _refusal(str(failure) + ".", _step("job", ["mail", "show", "--instance", _shown(selector), "--job", "<job>"],
                                                     "name the conversation Job")) from None
        held = mail.threads(authority.work_discussion(work_id), owed=mail.owes(authority.project_work(work_id)))
        shown = authority.work_display_id(work_id) or work_id
        # 0BG: written out first; only what was written is read (a failed write raises and marks nothing).
        code = command_errors.say({"job": shown, "work_id": work_id, "threads": held}, stream=stream, ensure_ascii=False)
        stream.flush()
        mail.mark_read(authority, owner, work_id, [one["record"]["message_id"] for thread in held
                                                   for one in thread["messages"] if one["record"]["dir"] == "in"])
    return code


# -- away (0G9) ---------------------------------------------------------------------------------------------------


def cmd_away(args, stream, clock):
    """0G9/0F8 (owner 2026-12-27): `mail away --message TEXT [--until WHEN]` sets this team's AWAY notice -- one
    document in the root of its mailbox (`mail.away_path`), replaced atomically, that every sender reads
    (`away_causes`) at `mail send` and in `mail list` -- and `mail away --clear` removes it. Mail still arrives while
    away; it is received as ever. Rerunning either is the same answer."""
    from baton_v12 import command_line, durable, mail
    from tools import instance
    selector = args.instance or instance.own_selector()
    document = instance.read(instance.selector_path(selector))
    config = _configured(selector, document)
    place = mail.away_path(config["mailbox"])
    words = ["mail", "away", "--instance", _shown(selector)]
    if args.clear:
        if args.until is not None:
            raise _refusal("--until goes with --message: a cleared notice has no end. Nothing was changed.",
                           _step("clear", words + ["--clear"], "end the AWAY notice"))
        try:
            os.unlink(place)
            durable.sync_directory(os.path.dirname(place))
        except FileNotFoundError:
            pass
        except OSError as failure:
            _relayed(mail.MailRefusal("the removal of " + place + " is not confirmed (" + (failure.strerror or type(failure).__name__)
                                      + "); rerun it"), _step("again", words + ["--clear"], "end it again"))
        print("team " + config["team"] + " is back: senders no longer see it AWAY (unless its manager is not running)",
              file=stream)
        return 0
    # Review r1 #10: each value by the one option rule (`--message=--clear` stays a message); a message that is not
    # one printable line (`command_line.verbatim`: a newline, a tab, a CR) is a fill, so the retry is printed.
    again = (words + (command_errors.option("--message", args.message) if command_line.verbatim(args.message)
                      else ["--message", "<text>"])
             + (command_errors.option("--until", args.until) if args.until is not None else []))
    try:
        until = mail.utc_instant(args.until) if args.until is not None else None
        notice = mail.away_document(message=args.message, set_at=clock(), set_by=config["team"], until=until,
                                    team_name=_team_name)
    except mail.MailRefusal as failure:
        _relayed(mail.MailRefusal(str(failure) + ". Nothing was set."),
                 _step("again", words + ["--message", "<text>"] + (["--until", "<when>"] if args.until is not None else []),
                       "set it again"))
    try:
        mail.write_document(place, notice)
    except (mail.MailRefusal, OSError) as failure:
        # Review r1 EDGE: a failed sync may follow a replacement that happened, so nothing is claimed either way.
        _relayed(mail.MailRefusal("the AWAY notice at " + place + " is not confirmed (" + str(failure) + "); rerun it"),
                 _step("again", again, "set it again"))
    # Review r2 EDGE: whether mail is received now is the manager's to say (`away_causes`), never assumed.
    stopped = mail.AWAY_STOPPED in [state for state, _ in away_causes(config["mailbox"], document["destination"])]
    print("team " + config["team"] + " is AWAY: every sender sees this notice at `mail send` and in `mail list` ("
          + notice_words(notice) + "); " + ("its manager is not running either, so nothing is received until it starts. "
                                             if stopped else "mail is still received. ")
          + "End it with: " + command_errors.shown(words + ["--clear"]), file=stream)
    return 0


# -- settle (092 M3) ------------------------------------------------------------------------------------------


def _settle_words(args, selector, **changed):
    from baton_v12.job_manager import mail_delivery
    given = dict(message=args.message, job=args.job, reason=args.reason, request_id=args.request_id)
    given.update(changed)
    return mail_delivery.settle_words(given["message"], given["job"], _shown(selector), reason=given["reason"],
                                      request=given["request_id"])


def cmd_settle(args, stream, clock):
    """`mail settle MSG --job J --reason TEXT` (plan 3.3): the owner's statement that a received message needs no
    worker, recorded as a post in the message's own `mail-<thread>` thread (`mail.settle_text`) and as that one
    message's settlement in the Job store for every Run of the Job (`mail_delivery.settle`), where the hold before
    INTEGRATE reads it (`mail_delivery.unhandled`). Nothing else is published or settled. One request id,
    one complete request; a rerun replays."""
    from uuid import UUID
    from baton_v12 import command_line, mail
    from baton_v12.authority import Refusal
    from baton_v12.authority.identity import derived
    from baton_v12.job_manager import JobStore, mail_delivery
    from baton_v12.records import read_rows
    from tools import instance, job_capture_command, owner_request
    from tools.job_manager import _utc_clock
    selector = args.instance or instance.own_selector()
    try:
        UUID(args.request_id)
    except ValueError:
        raise _refusal(command_line.operand("--request-id", args.request_id) + " is not a UUID ("
                       + command_errors.REQUEST_ID_HELP + ")",
                       _step("again", _settle_words(args, selector, request_id="<new-uuid>"), "settle it under a fresh id")) from None
    if not mail.is_uuid(args.message):
        raise _refusal(repr(args.message) + " is not a message id (a lowercase UUIDv4). Nothing was settled.",
                       _step("show", ["job", "status", args.job, "--instance", _shown(selector)], "see the Job's mail"))
    selector_path, owner, opened = job_capture_command._open(selector)
    document = instance.read(selector_path)
    with opened as authority:
        try:
            work_id = authority.resolve_work(args.job)
        except Refusal as failure:
            raise _refusal(str(failure) + ". Nothing was settled.",
                           _step("again", _settle_words(args, selector, job="<job>"), "name the conversation Job")) from None
        thread = mail.received_thread(authority.work_discussion(work_id), args.message)
        if thread is None:
            raise _refusal("Job " + args.job + " holds no received message " + args.message + "; settle names a message "
                           "another team sent to it. Nothing was settled.",
                           _step("show", ["job", "status", args.job, "--instance", _shown(selector)], "see the Job"))
        try:
            text = mail.settle_text(thread[len(mail.THREAD_PREFIX):], args.message, args.reason)
        except mail.MailRefusal as failure:
            _relayed(mail.MailRefusal(str(failure) + ". Nothing was settled."),
                     _step("again", _settle_words(args, selector, reason="<reason>"), "settle it with a shorter reason"))
        request = dict(request_id=args.request_id, verb=SETTLE_VERB, flags=SETTLE_FLAGS,
                       arguments=dict(message=args.message, job=work_id, reason=args.reason))
        if owner_request.matched(authority, owner, **request) is None:
            owner_request.bound(authority, owner, **request, act=lambda: authority.post_work_discussion(
                owner, work=work_id, thread=thread, body=text, operation_id=derived(args.request_id, "settle")))
        # THIS MESSAGE ALONE, settled for every Run of the Job (idempotent by Run and message).
        with JobStore.open(document["job_store"], authority_uuid=document["authority_uuid"], incarnation="mail-settle",
                           clock=_utc_clock()) as store:
            runs = [row["job_id"] for row in read_rows(store._connection, "stages", columns=("job_id",),
                                                       equal=(("work_id", work_id),), distinct=True).fetchall()]
            for run in runs:
                mail_delivery.settle(store, run, args.message, args.reason)
        shown = authority.work_display_id(work_id) or work_id
    print("settled message " + args.message + " on Job " + shown + " (" + work_id + "), recorded in its thread " + thread
          + "; it no longer holds " + (("Run " + ", ".join(runs)) if runs else "any Run") + ".", file=stream)
    return 0


def main(argv=None, *, stream=None, clock=None):
    stream = stream or sys.stdout
    args = parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    return {"setup": cmd_setup, "send": cmd_send, "receive": cmd_receive, "list": cmd_list, "show": cmd_show,
            "settle": cmd_settle, "away": cmd_away}[args.verb](
        args, stream, clock or _clock())


if __name__ == "__main__":
    sys.exit(command_errors.run(main, sys.argv[1:]))
