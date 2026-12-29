"""Cross-team mail (Job 092, owner approval 2026-12-23; v12/docs/MAIL.md): THE ONE OWNER OF THE FORMAT. Host only.

Teams on one host exchange messages as files. A sender publishes one envelope (`baton.mail/1`, canonical JSON) into
the receiving team's mailbox `new/` once (`durable.create`: an existing name is never replaced), after persisting the
same bytes in its own `outgoing/`; it then moves its copy to `sent/`. Each message, sent or received, is also one Work
discussion post in the thread `mail-<thread_id>` on its conversation Job: line 1 of the post is the record
(`baton.mail-post/1`), then a short human header, then the body.

This module owns every shape: the envelope, the post record and its classification, the mailbox's directories, the
registry entry (`baton.mail-registry/1`) and the instance configuration (`baton.mail-config/1`); and the mailbox file
acts, each through `durable` and the one owned-path check (`provider_policy.home.private_directory`). It imports no
`tools` module: a team name is checked by the predicate the caller passes (`instance_name.project_name`).
"""
import json
import os
import re
import stat
from uuid import UUID

from . import durable

SCHEMA = "baton.mail/1"
POST_SCHEMA = "baton.mail-post/1"
SETTLE_SCHEMA = "baton.mail-settle/1"
READ_SCHEMA = "baton.mail-read/1"
MARK_MEMBERS = ("schema", "thread_id", "message_id")
REGISTRY_SCHEMA = "baton.mail-registry/1"
CONFIG_SCHEMA = "baton.mail-config/1"
# 0C1: a reader of the message kind (`reply_required`) also advertises this, so a sender asks a reply only of a team
# whose instance reads it (an older instance refuses the unknown member; an FYI carries none and reads everywhere).
READS_KIND = SCHEMA + "+reply_required"
READS = (SCHEMA, READS_KIND)

# A post is one Work discussion post (`authority.discussion.MAX_BODY_BYTES`, 16 384 bytes encoded): a record line of
# at most 1 024 bytes, a newline, a header of at most 512 bytes, a blank line, then the body.
MAX_BODY_BYTES = 14800
MAX_RECORD_BYTES = 1024
MAX_HEADER_BYTES = 512
MAX_REPLIES = 16
MAX_REGARDING = 8
MAX_SUBJECT_CHARS = 200
# The subject is the header's one free text; this many bytes keep the header inside its bound whatever the teams.
MAX_SUBJECT_BYTES = 360
# The one advice for a body over the cap (the receiver cannot read the sender's repository, so citing a file in it is
# no substitute).
SPLIT = ("send it as several messages in the same thread (the first one starts the thread; each later one names it "
         "with --job and --thread), each at most " + str(MAX_BODY_BYTES) + " bytes")
# A Job reference another team names (its display or canonical id), never resolved here.
JOB = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
# Any envelope file larger than this is no envelope: a bounded read.
MAX_ENVELOPE_BYTES = 6 * MAX_BODY_BYTES + 16384
MAX_DOCUMENT_BYTES = 65536

THREAD_PREFIX = "mail-"
# 092 M2: thread names only `mail` commands open (`mail-` conversations, `mailr-` the later transition receipts), so
# owner guidance in `job thread open|post` can never be read as mail.
RESERVED_PREFIXES = (THREAD_PREFIX, "mailr-")
LABELS = ("later", "mail")
NEW, DONE, BAD, OUTGOING, SENT, RECEIPTS = "new", "done", "bad", "outgoing", "sent", "receipts"
DIRECTORIES = (NEW, DONE, BAD, OUTGOING, SENT, RECEIPTS)
# What status calls a message in each of the sender's directories (r2 EDGE: never "unpublished").
SENDER_STATE = {OUTGOING: "publication not confirmed", SENT: "sent"}

MEMBERS = {"schema", "message_id", "thread_id", "in_reply_to", "from", "to", "subject", "regarding", "created_at",
           "body"}
OPTIONAL = {"closes", "reply_required"}
# 0C1 (owner 2026-12-25): every message has its kind, chosen by the sender: REPLY NEEDED (`reply_required`) or FYI
# (the default, the member absent; so every earlier message reads as FYI). The words open the message's head.
REPLY_NEEDED, FYI = "REPLY NEEDED", "FYI"
KIND = "reply_required"
RECORD_MEMBERS = ("schema", "message_id", "thread_id", "dir", "team", "in_reply_to", "closes", "created_at")
DIRECTIONS = ("in", "out")


class MailRefusal(ValueError):
    """A mail document, operand or mailbox that cannot be used; the message says why and what fixes it."""


def _pairs(pairs):
    from .contracts.canonical import unique_members
    return unique_members(pairs, MailRefusal)


def canonical(document):
    """THE byte form of every mail document: the contracts' one canonical JSON (`contracts.canonical_bytes`)."""
    from .contracts.canonical import canonical_bytes
    return canonical_bytes(document)


def loads(payload, what):
    """One JSON object from `payload` (bytes), a duplicate member refused."""
    try:
        document = json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs)
    except MailRefusal as refusal:
        raise MailRefusal(what + " is not one mail document: " + str(refusal)) from None
    except (UnicodeError, ValueError) as failure:
        raise MailRefusal(what + " is not valid UTF-8 JSON (" + str(failure) + ")") from None
    except RecursionError:
        # Review 09N r1 EDGE: a deeply nested document is no envelope, and never stops a scan.
        raise MailRefusal(what + " nests deeper than any mail document") from None
    if type(document) is not dict:
        raise MailRefusal(what + " is not a JSON object")
    return document


def is_uuid(value):
    """A canonical lowercase UUIDv4."""
    try:
        return type(value) is str and str(UUID(value)) == value and UUID(value).version == 4
    except ValueError:
        return False


def _uuid(value, what):
    if not is_uuid(value):
        raise MailRefusal(what + " is " + repr(value) + "; it is a lowercase UUIDv4")
    return value


def _team(value, what, team_name):
    if type(value) is not str or not team_name(value):
        raise MailRefusal(what + " is " + repr(value) + "; a team name follows the project-name rule (lowercase "
                          "letters, digits, '.', '_' and '-', at most 63 characters)")
    return value


def _job(value, what):
    if type(value) is not str or JOB.match(value) is None:
        raise MailRefusal(what + " is " + repr(value) + "; a Job reference is 1-64 letters, digits, '.', '_' or '-'")
    return value


def check_subject(value):
    if (type(value) is not str or not value.strip() or len(value) > MAX_SUBJECT_CHARS or "\n" in value or "\r" in value
            or not _text(value)):
        raise MailRefusal("the subject is 1-" + str(MAX_SUBJECT_CHARS) + " characters of text on one line")
    if len(value.encode("utf-8")) > MAX_SUBJECT_BYTES:
        raise MailRefusal("the subject is " + str(len(value.encode("utf-8"))) + " bytes of UTF-8; it is at most "
                          + str(MAX_SUBJECT_BYTES) + ": shorten it")
    return value


def _text(value):
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\x00" not in value


def check_body(value):
    """The body: nonblank text of at most MAX_BODY_BYTES of UTF-8. An over-cap body is refused with the fix: send it
    as several messages in the same thread (the receiver cannot read the sender's repository, so citing a file in it
    is no substitute)."""
    if type(value) is not str or not _text(value) or not value.strip():
        raise MailRefusal("the body is nonblank UTF-8 text")
    check_body_size(len(value.encode("utf-8")))
    return value


def check_body_size(size, whole=True):
    """THE ONE BODY BYTE LIMIT (review r2 K): `size` bytes of UTF-8 over MAX_BODY_BYTES are refused with the split
    advice. `whole` is False when `size` counts only a bounded read of a longer body, which is then "over" the cap."""
    if size > MAX_BODY_BYTES:
        raise MailRefusal("the body is " + (str(size) if whole else "over " + str(MAX_BODY_BYTES)) + " bytes of UTF-8 "
                          "and a message carries at most " + str(MAX_BODY_BYTES) + ": " + SPLIT + ". Nothing was sent")


def check_replies(values):
    values = list(values)
    if len(values) > MAX_REPLIES:
        raise MailRefusal("a message answers at most " + str(MAX_REPLIES) + " messages (in_reply_to); this one names "
                          + str(len(values)) + ": answer the rest in another message of the same thread")
    for value in values:
        _uuid(value, "a replied message id")
    if len(set(values)) != len(values):
        raise MailRefusal("in_reply_to names one message more than once")
    return values


def check_regarding(values, team_name):
    values = list(values)
    if len(values) > MAX_REGARDING:
        raise MailRefusal("a message is regarding at most " + str(MAX_REGARDING) + " Jobs; this one names " + str(len(values)))
    seen = set()
    for value in values:
        if type(value) is not dict or set(value) != {"team", "job"}:
            raise MailRefusal("each regarding entry is {team, job}")
        key = (_team(value["team"], "a regarding team", team_name), _job(value["job"], "a regarding Job"))
        if key in seen:
            raise MailRefusal("regarding names " + key[0] + "/" + key[1] + " more than once")
        seen.add(key)
    return values


def check_envelope(document, team_name):
    """`document` (already parsed) as a `baton.mail/1` envelope: the closed member set, every member's rule."""
    if type(document) is not dict:
        raise MailRefusal("an envelope is a JSON object")
    missing, extra = MEMBERS - set(document), set(document) - MEMBERS - OPTIONAL
    if missing or extra:
        raise MailRefusal("an envelope has exactly the members " + ", ".join(sorted(MEMBERS)) + " and optionally "
                          "closes and reply_required; " + ("missing " + ", ".join(sorted(missing)) if missing else "")
                          + ("; " if missing and extra else "") + ("unknown " + ", ".join(sorted(extra)) if extra else ""))
    if document["schema"] != SCHEMA:
        raise MailRefusal("this build reads " + SCHEMA + ", not " + repr(document["schema"]))
    _uuid(document["message_id"], "message_id")
    _uuid(document["thread_id"], "thread_id")
    if type(document["in_reply_to"]) is not list:
        raise MailRefusal("in_reply_to is a list of message ids")
    check_replies(document["in_reply_to"])
    sender, receiver = document["from"], document["to"]
    if type(sender) is not dict or set(sender) != {"team", "job"}:
        raise MailRefusal("from is {team, job}")
    _team(sender["team"], "from.team", team_name)
    if sender["job"] is not None:
        _job(sender["job"], "from.job")
    if type(receiver) is not dict or set(receiver) != {"team"}:
        raise MailRefusal("to is {team}")
    _team(receiver["team"], "to.team", team_name)
    check_subject(document["subject"])
    if type(document["regarding"]) is not list:
        raise MailRefusal("regarding is a list of {team, job}")
    check_regarding(document["regarding"], team_name)
    if "closes" in document and document["closes"] is not True:
        raise MailRefusal("closes, when present, is true")
    if KIND in document and document[KIND] is not True:
        raise MailRefusal("reply_required, when present, is true")
    if document.get("closes") and document.get(KIND):
        raise MailRefusal(CLOSING_ASKS_NOTHING)
    from .authority.errors import Refusal
    from .authority.identity import check_timestamp
    try:
        check_timestamp(document["created_at"], what="created_at")
    except Refusal as refusal:
        raise MailRefusal(str(refusal)) from None
    check_body(document["body"])
    return document


CLOSING_ASKS_NOTHING = "a message that closes its thread asks nothing, so it is never reply-required"


def envelope(*, message_id, thread_id, in_reply_to, sender, sender_job, receiver, subject, regarding, closes,
             created_at, body, team_name, reply_required=False):
    """One checked envelope document."""
    document = {"schema": SCHEMA, "message_id": message_id, "thread_id": thread_id, "in_reply_to": list(in_reply_to),
                "from": {"team": sender, "job": sender_job}, "to": {"team": receiver}, "subject": subject,
                "regarding": [dict(one) for one in regarding], "created_at": created_at, "body": body,
                **({"closes": True} if closes else {}), **({KIND: True} if reply_required else {})}
    return check_envelope(document, team_name)


def parse_envelope(payload, team_name, what="the envelope"):
    """An envelope file's bytes, checked: bounded, UTF-8 JSON, no duplicate member, every rule."""
    if len(payload) > MAX_ENVELOPE_BYTES:
        raise MailRefusal(what + " is larger than any envelope (" + str(len(payload)) + " bytes)")
    try:
        return check_envelope(loads(payload, what), team_name)
    except MailRefusal as refusal:
        said = str(refusal)
        raise MailRefusal(said if said.startswith(what) else what + ": " + said) from None


def thread_name(thread_id):
    """The Work thread a mail thread is held in: `mail-<thread_id>`, 41 characters, a valid thread name."""
    return THREAD_PREFIX + _uuid(thread_id, "thread_id")


def record(document, direction, team):
    """The post record of `document` as `direction` ("in" or "out") with `team` (the other side)."""
    if direction not in DIRECTIONS:
        raise MailRefusal("a post record's dir is in or out")
    held = {"schema": POST_SCHEMA, "message_id": document["message_id"], "thread_id": document["thread_id"],
            "dir": direction, "team": team, "in_reply_to": list(document["in_reply_to"]),
            "closes": bool(document.get("closes")), "created_at": document["created_at"],
            **({KIND: True} if document.get(KIND) else {})}
    line = canonical(held)
    if len(line) > MAX_RECORD_BYTES:
        raise MailRefusal("the post record is " + str(len(line)) + " bytes; it is at most " + str(MAX_RECORD_BYTES))
    return held


SUBJECT = "Subject: "
# The header's last line: who wrote to whom (team names follow the project-name rule: no spaces).
FROM_TO = re.compile(r"From (\S+) to (\S+)\Z")


def heading(subject, sender, receiver):
    """THE ONE RENDERING of who wrote what to whom: the subject line, then `From <sender> to <receiver>` (`header`
    of one message; a broadcast's Job objective names `TO_ALL` as its receiver)."""
    return SUBJECT + subject + "\nFrom " + sender + " to " + receiver


def header(document):
    """The human lines after the record: the subject, then who wrote to whom."""
    text = heading(document["subject"], document["from"]["team"], document["to"]["team"])
    if len(text.encode("utf-8")) > MAX_HEADER_BYTES:
        raise MailRefusal("the header is over " + str(MAX_HEADER_BYTES) + " bytes: shorten the subject")
    return text


def kind(record):
    """0C1: the kind of one message (its envelope or post record): REPLY_NEEDED or FYI (no member: every earlier one)."""
    return REPLY_NEEDED if isinstance(record, dict) and record.get(KIND) is True else FYI


def head(record, header):
    """0C1 (owner 2026-12-25): THE HEAD a reader sees of one message: its kind on the first line, then its header.
    Derived from the record, never stored, so an earlier message reads `FYI` (`post_parts`: `mail show --job`, worker
    delivery and the TUI all take it from there)."""
    return kind(record) + "\n" + header


def message_facts(record, header):
    """0BK: `{sender, receiver, subject}` of one mail post (`post_parts`' record and header): the SENDING and the
    RECEIVING team and the subject as `header` wrote them. A header that does not say keeps the record's other side
    (`team`, by `dir`) and None for what is not known. The participant that recorded the post is neither."""
    lines = header.split("\n") if type(header) is str else []
    # 0C1: the head's first line is the kind (`head`); the subject is the first `Subject: ` line.
    subject = next((line[len(SUBJECT):] for line in lines[:2] if line.startswith(SUBJECT)), None)
    named = FROM_TO.match(lines[-1]) if lines else None
    if named:
        return dict(sender=named.group(1), receiver=named.group(2), subject=subject)
    incoming = record.get("dir") == "in"
    return dict(sender=record.get("team") if incoming else None, receiver=None if incoming else record.get("team"), subject=subject)


def post_text(document, direction):
    """The Work discussion post of one message: record line, header, blank line, body."""
    team = document["to"]["team"] if direction == "out" else document["from"]["team"]
    return canonical(record(document, direction, team)).decode("utf-8") + "\n" + header(document) + "\n\n" + document["body"]


# 089 (owner 2026-12-27): a broadcast (`mail send --to-all`) is one message per receiving team, each its own envelope
# in its own thread on the sender's ONE conversation Job; nothing in the envelope names a broadcast, so every receiver
# reads an ordinary message. The SENDER keeps its identity: one broadcast record (`baton.mail-broadcast/1`) in its own
# mailbox's `broadcasts/`, written once before anything is bound, naming the request, the instant, the Job and the
# roster of receiving teams with each copy's message and thread. `mail list|show` and every rerun read it.
TO_ALL = "every registered team"
BROADCAST_SCHEMA = "baton.mail-broadcast/1"
BROADCASTS = "broadcasts"
BROADCAST_MEMBERS = {"schema", "broadcast_id", "request_id", "team", "job", "subject", "body_sha256", "regarding",
                     "created_at", "teams"}
MAX_BROADCAST_BYTES = 1 << 20


def objective(document, receiver=None):
    """A conversation Job's objective: the rendered first message (`heading` and body); `receiver` names whom it went
    to when that is not the envelope's team (a broadcast: `TO_ALL`)."""
    return heading(document["subject"], document["from"]["team"], receiver or document["to"]["team"]) + "\n\n" + document["body"]


def broadcast_ids(request_id, team):
    """(message id, thread id) of the copy of broadcast `request_id` for `team`: derived from the request and the
    team, so a retry under the same request id composes the same message in the same thread for each team."""
    from .authority.identity import derived
    return derived(request_id, "mail", "to-all", team), derived(request_id, "thread", "to-all", team)


def broadcast_record(*, request_id, team, job, subject, body_sha256, regarding, created_at, teams, team_name,
                     reply_required=False):
    """One checked broadcast record: what `mail send --to-all` under `request_id` composed, its receiving `teams`
    (names) each with its copy's ids (`broadcast_ids`)."""
    from .authority.identity import derived
    return check_broadcast({"schema": BROADCAST_SCHEMA, "broadcast_id": derived(request_id, "broadcast"),
                            "request_id": request_id, "team": team, "job": job, "subject": subject,
                            "body_sha256": body_sha256, "regarding": [dict(one) for one in regarding],
                            "created_at": created_at, **({KIND: True} if reply_required else {}),
                            "teams": [dict(zip(("team", "message_id", "thread_id"), (one,) + broadcast_ids(request_id, one)))
                                      for one in teams]}, team_name)


def check_broadcast(document, team_name):
    if type(document) is not dict or not BROADCAST_MEMBERS <= set(document) <= BROADCAST_MEMBERS | {KIND}:
        raise MailRefusal("a broadcast record has exactly the members " + ", ".join(sorted(BROADCAST_MEMBERS))
                          + " and optionally reply_required")
    if document["schema"] != BROADCAST_SCHEMA:
        raise MailRefusal("this build reads broadcast records " + BROADCAST_SCHEMA + ", not " + repr(document["schema"]))
    for key in ("broadcast_id", "request_id"):
        _uuid(document[key], key)
    _team(document["team"], "the broadcasting team", team_name)
    _job(document["job"], "the broadcast's Job")
    check_subject(document["subject"])
    check_regarding(document["regarding"], team_name)
    if KIND in document and document[KIND] is not True:
        raise MailRefusal("reply_required, when present, is true")
    if type(document["body_sha256"]) is not str or re.fullmatch(r"[0-9a-f]{64}", document["body_sha256"]) is None:
        raise MailRefusal("body_sha256 is a SHA-256 in lowercase hexadecimal")
    if type(document["created_at"]) is not str or type(document["teams"]) is not list or not document["teams"]:
        raise MailRefusal("a broadcast record names its instant and at least one receiving team")
    seen = set()
    for one in document["teams"]:
        if type(one) is not dict or set(one) != {"team", "message_id", "thread_id"}:
            raise MailRefusal("each receiving team of a broadcast record is {team, message_id, thread_id}")
        if (_team(one["team"], "a receiving team", team_name) in seen or one["team"] == document["team"]
                or (one["message_id"], one["thread_id"]) != broadcast_ids(document["request_id"], one["team"])):
            raise MailRefusal("a broadcast record names team " + one["team"] + " twice, names its own team, or names "
                              "ids its request does not derive")
        seen.add(one["team"])
    return document


def broadcast_file(broadcast_id):
    return _uuid(broadcast_id, "broadcast_id") + ".json"


def read_broadcast(mailbox, broadcast_id, team_name):
    """This team's broadcast record `broadcast_id`, checked, or None when it holds none."""
    place = os.path.join(mailbox, BROADCASTS, broadcast_file(broadcast_id))
    payload = read_file(place, MAX_BROADCAST_BYTES)
    if payload is None:
        return None
    held = check_broadcast(loads(payload, place), team_name)
    if held["broadcast_id"] != broadcast_id:
        raise MailRefusal(place + " records broadcast " + held["broadcast_id"] + ", not " + broadcast_id)
    return held


def keep_broadcast(mailbox, document, team_name):
    """Write broadcast record `document` into this team's `broadcasts/` ONCE (made private when absent), BEFORE its
    request is bound; an existing record is never replaced and is returned as it stands (the first run's)."""
    payload = canonical(document)
    if len(payload) > MAX_BROADCAST_BYTES:
        raise MailRefusal("a broadcast to " + str(len(document["teams"])) + " teams is over the "
                          + str(MAX_BROADCAST_BYTES) + "-byte record of its roster")
    durable.make_directory(os.path.join(mailbox, BROADCASTS), 0o700)
    fd = private(os.path.join(mailbox, BROADCASTS), "the mailbox directory")
    try:
        durable.create(broadcast_file(document["broadcast_id"]), payload, mode=0o600, directory=fd, exact_mode=0o600)
    except FileExistsError:
        pass
    finally:
        os.close(fd)
    return read_broadcast(mailbox, document["broadcast_id"], team_name)


def broadcasts(mailbox, team_name):
    """[(broadcast id, its record or the MailRefusal saying why it is unreadable)] of this team's `broadcasts/`, by
    instant then id ([] when it sent none)."""
    place = os.path.join(mailbox, BROADCASTS)
    if not os.path.lexists(place):
        return []
    found = []
    for one in entries(mailbox, BROADCASTS):
        try:
            found.append((one, read_broadcast(mailbox, one, team_name)))
        except MailRefusal as failure:
            found.append((one, failure))
    return sorted(found, key=lambda pair: (pair[1]["created_at"] if isinstance(pair[1], dict) else "", pair[0]))


def delivery(mailbox, record):
    """Each receiving team of broadcast `record` with the state of its copy here: `SENDER_STATE` of the directory
    holding it, else "not delivered" (nothing was persisted for it yet)."""
    return [dict(one, state=SENDER_STATE.get(held(mailbox, one["message_id"])[0], NOT_DELIVERED)) for one in record["teams"]]


NOT_DELIVERED = "not delivered"


def _line_one(thread, body, schema, members, optional=()):
    """The canonical JSON object on line 1 of a post in a `mail-*` thread with exactly `members` (and any of
    `optional`) and schema `schema` whose thread_id names that thread, else None (`post_record` and `_mark` read it)."""
    if type(thread) is not str or not thread.startswith(THREAD_PREFIX) or type(body) is not str:
        return None
    line = body.split("\n", 1)[0].encode("utf-8")
    if len(line) > MAX_RECORD_BYTES:
        return None
    try:
        held = loads(line, "a post record")
    except MailRefusal:
        return None
    if (set(held) - set(optional) != set(members) or len(held) != len(set(held)) or held["schema"] != schema or not is_uuid(held["message_id"])
            or not is_uuid(held["thread_id"]) or thread != THREAD_PREFIX + held["thread_id"]):
        return None
    from .contracts import ContractRefusal
    try:
        return held if canonical(held) == line else None
    except ContractRefusal:
        return None


def post_record(thread, body):
    """THE CLASSIFICATION (r2 EDGE): a post is mail only when it is in a `mail-*` thread AND its line 1 is a valid
    `baton.mail-post/1` record of that thread; then its record, else None. Anything else is ordinary discussion."""
    held = _line_one(thread, body, POST_SCHEMA, RECORD_MEMBERS, (KIND,))
    if held is None or (held.get(KIND, True) is not True or held["dir"] not in DIRECTIONS or type(held["team"]) is not str or type(held["in_reply_to"]) is not list
                        or not all(is_uuid(one) for one in held["in_reply_to"]) or len(held["in_reply_to"]) > MAX_REPLIES
                        or type(held["closes"]) is not bool or type(held["created_at"]) is not str):
        return None
    return held


def _mark(thread, body, schema):
    held = _line_one(thread, body, schema, MARK_MEMBERS)
    return None if held is None else held["message_id"]


def read_record(thread, body):
    """0BG: the message id a read mark (`read_text`, line 1) marks read in its own thread, else None. A read mark is
    no mail and no owner guidance: the worker inbox skips it (`worker_inbox._work_posts`)."""
    return _mark(thread, body, READ_SCHEMA)


def read_mark(thread, body):
    """0BG (owner 2026-12-25): the incoming message id a post marks READ for this team, else None: a read mark
    (`read_text`, written by `mail show --job` and `mail receive`, `mark_read`) or an owner settlement (`settle_text`;
    settling also reads, reading never settles)."""
    return read_record(thread, body) or _mark(thread, body, SETTLE_SCHEMA)


def read_text(thread_id, message_id):
    """0BG: this team's read mark of incoming message `message_id`: line 1 a `baton.mail-read/1` record, then words.
    Posted in the message's own `mail-<thread>` thread on this instance only; it is no mail post (`post_record`)."""
    return canonical({"schema": READ_SCHEMA, "thread_id": _uuid(thread_id, "thread_id"),
                      "message_id": _uuid(message_id, "message_id")}).decode("utf-8") + "\nRead by this team: message " + message_id


def presented(thread, body):
    """0C1: THE TEXT a reader is given of one mail post: its record line, then its head (`head`: the kind first),
    then its body -- `post_parts` joined again; a post that is no mail is returned as it is. Worker delivery during a
    turn carries it (`worker_inbox`), so the catch-up and a redelivery open the head with the kind as a launch does."""
    parts = post_parts(thread, body)
    if parts is None:
        return body
    return body.split("\n", 1)[0] + "\n" + parts[1] + "\n\n" + parts[2]


def post_parts(thread, body):
    """092 M3: (record, head, text) of a mail post (`post_text`'s three parts), or None for a post that is no mail.
    0C1: the head is the stored header under the message's kind (`head`)."""
    held = post_record(thread, body)
    if held is None:
        return None
    rest = body.split("\n", 1)[1] if "\n" in body else ""
    header, _, text = rest.partition("\n\n")
    return held, head(held, header), text


def send_words(instance, *, to=None, subject=None, body_file=None, body=None, thread=None, job=None, reply_to=(),
               regarding=(), closes=False, reply_required=False, request_id, to_all=False):
    """THE ONE argv words of `mail send` after the installed executable, `--instance` included (`mail send`'s own
    rerun steps and the launch hold's close-with-a-summary exit). 089: `to_all` is the broadcast (`--to-all`)."""
    from .command_line import option
    words = ["mail", "send", "--instance", instance] + (["--to-all"] if to_all else [])
    # 089 review r1: each value through THE ONE option rule, so a value starting with "-" stays that option's value.
    for flag, value in (("--to", to), ("--subject", subject), ("--body-file", body_file), ("--body", body),
                        ("--thread", thread), ("--job", job)):
        if value is not None:
            words += option(flag, value)
    for flag, values in (("--reply-to", reply_to), ("--regarding", regarding)):
        for value in values or ():
            words += option(flag, value)
    return words + (["--closes"] if closes else []) + (["--reply-required"] if reply_required else []) + ["--request-id", request_id]


def setup_words(instance, **extra):
    """THE ONE argv words of `mail setup` after the installed executable (`mail`'s own setup exits and the launch
    hold's, when this instance's mail is not set up)."""
    words = ["mail", "setup", "--instance", instance]
    for flag, value in extra.items():
        words += ["--" + flag, value]
    return words


def settle_text(thread_id, message_id, reason):
    """092 M3: the owner's statement that message `message_id` needs no worker delivery (`mail settle`): line 1 a
    `baton.mail-settle/1` record, then the reason. Posted in the message's own `mail-<thread>` thread; it is no mail
    post (`post_record` reads None), so it never counts as a message."""
    _uuid(thread_id, "thread_id")
    _uuid(message_id, "message_id")
    if type(reason) is not str or not reason.strip() or "\x00" in reason:
        raise MailRefusal("a settle reason is nonblank text")
    text = canonical({"schema": SETTLE_SCHEMA, "thread_id": thread_id, "message_id": message_id}).decode("utf-8") \
        + "\nOwner settled message " + message_id + ": " + reason
    if len(text.encode("utf-8")) > MAX_BODY_BYTES:
        raise MailRefusal("a settle reason is at most about " + str(MAX_BODY_BYTES - 256) + " bytes")
    return text


def reserved(thread):
    """True for a thread name only `mail` commands open (`RESERVED_PREFIXES`), judged on its CANONICAL spelling
    (review 09N r1 C-e: the Authority lowercases `Mail-...` to `mail-...`). A name the Authority would refuse anyway
    is not reserved here."""
    from .authority.errors import Refusal
    from .authority.labels import canonical_label
    try:
        return canonical_label(thread, what="a Work thread name").startswith(RESERVED_PREFIXES)
    except Refusal:
        return False


def owes(work):
    """092 M4: whether a Job (its projected Work record) owes its mail, `turn`'s `owed`: every Job but a closed one,
    whose thread continues on a new Job holding a copy of its history."""
    return not (isinstance(work, dict) and work.get("status") == "closed")


def turn(rows, owed=True, read=()):
    """THE TURN STATE of one thread (plan 2.3), derived on read from its records in publication order. 0C1 (owner
    2026-12-25): every message is REPLY NEEDED or FYI (`kind`), and only a reply-required one is owed an answer.
    `owed` the incoming reply-required messages no later outgoing record answers (`in_reply_to`), read or not -- none
    while the thread is closed, whichever side closed it; `for_us` the incoming messages we have not read -- not
    answered and none marked read (`read`, the ids `read_marks` found in the thread; 0BG: a closing message is new for
    its receiver until read) -- and every owed one; `read` the incoming ones marked read, not answered and not owed;
    `waiting` the outgoing reply-required ones no incoming record answers, none while the thread is closed (0B0); an
    FYI never waits; `answered` the messages, either way, a record of the other side answers; `closed` when the last record closes the thread, `reopened_by` the message after the last
    closing one, from which a closed thread's owed and waiting count again. 092 M4, THE ONE OUTSTANDING POLICY: on a
    Job that does not owe its mail (`owed` False: a closed Job, whose thread continues on a new Job holding a copy of
    its history) nothing is for us, owed or waiting; every view reads it here."""
    shut = [number for number, row in enumerate(rows) if row["closes"]]
    closed = bool(rows) and rows[-1]["closes"]
    state = dict(for_us=[], waiting=[], read=[], owed=[], answered=[], closed=closed,
                 reopened_by=rows[shut[-1] + 1]["message_id"] if shut and shut[-1] + 1 < len(rows) else None)
    if not owed:
        return state
    side = {row["message_id"]: row["dir"] for row in rows}
    answered = {one for row in rows for one in row["in_reply_to"] if side.get(one, row["dir"]) != row["dir"]}
    seen, asked = answered | set(read), {row["message_id"] for row in rows if kind(row) == REPLY_NEEDED} - answered
    due = set() if closed else asked
    return dict(state, owed=[row["message_id"] for row in rows if row["dir"] == "in" and row["message_id"] in due],
                answered=[row["message_id"] for row in rows if row["message_id"] in answered],
                for_us=[row["message_id"] for row in rows if row["dir"] == "in" and (row["message_id"] not in seen or row["message_id"] in due)],
                read=[row["message_id"] for row in rows if row["dir"] == "in" and row["message_id"] in set(read) - answered - due],
                waiting=[row["message_id"] for row in rows if row["dir"] == "out" and row["message_id"] in due])


def recorded(authority, thread_id, message_id, direction):
    """(the Work's canonical id, the post's body) of the `direction` post of `message_id` in a `mail-<thread_id>`
    thread, else None. Keyed by the thread and the record alone, never by a request binding, so it answers the same
    after a move (export and load keep threads and posts): THE ONE "was this message already recorded" read of send
    and intake."""
    name = thread_name(thread_id)
    for work in authority.work_of_thread(name):
        for post in authority.work_discussion(work, name)["posts"]:
            row = post_record(name, post["body"])
            if row is not None and row["message_id"] == message_id and row["dir"] == direction:
                return work, post["body"]
    return None


def records(discussion):
    """{thread name: [record, ...]} of every mail post in one Work's discussion (`Authority.work_discussion`), in
    publication order."""
    held = {}
    for post in discussion["posts"]:
        one = post_record(post["thread"], post["body"])
        if one is not None:
            held.setdefault(post["thread"], []).append(one)
    return held


def read_marks(posts):
    """0BG: {thread name: {message id, ...}} marked read (`read_mark`) among `posts` (each `{thread, body}`; line 1 is
    enough), what `turn` takes as `read`."""
    held = {}
    for post in posts:
        one = read_mark(post.get("thread"), post.get("body"))
        if one is not None:
            held.setdefault(post["thread"], set()).add(one)
    return held


def counts(discussion, owed=True):
    """092 M4 (owner 2026-12-23): THE COUNT of one Work's conversation, over its discussion (`records`; a post's
    line 1 is enough): `total` every mail post of its `mail-*` threads, in and out; `new` the messages for us (`turn`:
    not read yet, closed thread or not, and every reply-required one we owe an answer) and `waiting` our
    reply-required ones no incoming one answers, none of a closed thread, as message ids in publication order; 0C1:
    `owed`, present when there is any, the reply-required ones we owe. The Jobs list's MAIL column, the TUI's Messages
    tab and `status` all read this; `owed` as `turn` says (False for a closed Job)."""
    discussion = discussion if isinstance(discussion, dict) else {"posts": []}
    marks, threads = read_marks(discussion["posts"]), records(discussion)
    turns = [turn(rows, owed, marks.get(name, ())) for name, rows in threads.items()]
    due = [one for held in turns for one in held["owed"]]
    return dict(total=sum(len(rows) for rows in threads.values()), new=[one for held in turns for one in held["for_us"]],
                waiting=[one for held in turns for one in held["waiting"]], **({"owed": due} if due else {}))


def summary(discussion, owed=True):
    """092 M4: a Work's published mail member `{total, new, waiting}` (numbers, `counts`), or None without mail. 0C1:
    with `owed` when we owe replies: one `{message_id, team, subject, created_at, number}` per owed message, `number`
    its place among the Job's mail messages (`numbers`), `subject` None when the post's
    head was not read (a post's record and head are enough: `read_snapshot` keeps both)."""
    held = counts(discussion, owed)
    if not held["total"]:
        return None
    result = dict(total=held["total"], new=len(held["new"]), waiting=len(held["waiting"]))
    if held.get("owed"):
        posts = (discussion or {}).get("posts") or ()
        numbered, found = numbers(posts), {}
        for post in posts:
            parts = post_parts(post.get("thread"), post.get("body"))
            if parts is not None and parts[0]["dir"] == "in" and parts[0]["message_id"] in held["owed"]:
                record = parts[0]
                found.setdefault(record["message_id"], dict(message_id=record["message_id"], team=record["team"],
                                                            subject=message_facts(record, parts[1])["subject"],
                                                            created_at=record["created_at"], number=numbered[record["message_id"]]))
        result["owed"] = [found[one] for one in held["owed"] if one in found]
    if held["waiting"]:
        # 0G9 (review r1 #4): whom our waiting messages wait on, {team: count}, so the sender's status names a team that
        # is AWAY beside them whether or not it has received them.
        teams = {row["message_id"]: row["team"] for rows in records(discussion).values() for row in rows}
        result["waiting_on"] = {}
        for one in held["waiting"]:
            result["waiting_on"][teams[one]] = result["waiting_on"].get(teams[one], 0) + 1
    return result


def numbers(posts, parts_of=None):
    """0C1: THE NUMBER of each mail message of one Job, {message id: n}: its place among the Job's mail posts in
    publication order, 1 the first, as `total` counts them (owner posts and read marks are not mail). A reply owed
    names it (`owed_line`, "mail #n") and the TUI's Messages tab marks the same number on that message. `parts_of` as
    `threads` takes it (a caller that already split its posts)."""
    held = {}
    for post in posts or ():
        parts = parts_of(post) if parts_of is not None else post_parts(post.get("thread"), post.get("body"))
        record = parts[0] if parts is not None else None
        if record is not None:
            held.setdefault(record["message_id"], len(held) + 1)
    return held


def owed_line(one):
    """0C1 (owner 2026-12-25): THE WORDS of one reply we owe (`summary`'s `owed` entry), an act due like an owner
    decision: "reply owed to <team>: <subject> (mail #n, since <time>)", n its mail number (`numbers`), never the
    position of a list that also holds owner posts."""
    return ("reply owed to " + str(one.get("team")) + ": " + str(one.get("subject") or "(subject not read)") + " (mail #"
            + str(one.get("number")) + ", since " + str(one.get("created_at")) + ")")


def unreceived_line(one):
    """0G9 (owner 2026-12-27): THE WORDS of one reply-required message of ours another team has not received (the
    instance member's `unreceived` entry, `tools/mail_command.unreceived`): "not received by <team> (AWAY: <why>):
    <subject> (REPLY NEEDED, message <id>, sent <time>)", or "... after N minutes ..." when the team is not AWAY."""
    return ("not received by " + str(one.get("team")) + (" (AWAY: " + str(one["away"]) + ")" if one.get("away") else
            " after " + str(UNRECEIVED_SECONDS // 60) + " minutes") + ": " + str(one.get("subject")) + " (" + REPLY_NEEDED
            + ", message " + str(one.get("message_id")) + ", sent " + str(one.get("sent_at")) + ")")


def threads(discussion, parts_of=None, owed=True):
    """092 M4: THE CONVERSATION of one Work's discussion, thread by thread in first-post order: `{thread_id, team,
    closed, reopened_by, for_us, owed, waiting, read, answered, messages: [{kind, record, header, body}]}` (`turn`,
    `post_parts`; 0C1: each message's `kind` and its head, the kind on its first line). `mail show --job` prints it
    and the TUI's Messages tab tags each message from it. `parts_of(post)` reads one post's parts (default
    `post_parts`; a caller that already split its posts passes its own); `owed` as `turn` says."""
    held, posts = {}, (discussion or {}).get("posts") or () if isinstance(discussion, dict) else ()
    for post in posts:
        parts = parts_of(post) if parts_of is not None else post_parts(post.get("thread"), post.get("body"))
        if parts is not None:
            held.setdefault(post["thread"], []).append(parts)
    marks, result = read_marks(posts), []
    for name, rows in held.items():
        state = turn([one[0] for one in rows], owed, marks.get(name, ()))
        result.append(dict(thread_id=name[len(THREAD_PREFIX):], team=rows[-1][0]["team"], closed=state["closed"],
                           reopened_by=state["reopened_by"], for_us=state["for_us"], owed=state["owed"], waiting=state["waiting"],
                           read=state["read"], answered=state["answered"], messages=[dict(kind=kind(record), record=record, header=header, body=body)
                                                         for record, header, body in rows]))
    return result


def received_thread(discussion, message_id):
    """The `mail-<thread>` name holding received (`in`) message `message_id` in one Work's discussion, else None
    (`mail settle` and `mark_read` find a message by it)."""
    return next((name for name, rows in records(discussion).items() for row in rows
                 if row["message_id"] == message_id and row["dir"] == "in"), None)


def mark_read(authority, owner, work_id, message_ids):
    """0BG (owner 2026-12-25), THE ONE READ: mark READ for this team each of `message_ids` (incoming messages a `mail`
    command wrote out: `mail show --job`, `mail receive`) that Work `work_id` holds unread -- counted as owed even on
    a closed Job, so a message read there stays read on the Job its thread continues on (its read marks are copied
    with its history) -- one read mark post (`read_text`) in its own thread, in this instance's Authority only. Idempotent: its operation id is
    derived from the Work and the message, so a rerun or a second reader replays. Reading only clears `new`: it
    settles nothing (no Run's mail hold, no integration, no worker delivery). Returns the ids marked now."""
    from .authority.identity import derived
    discussion = authority.work_discussion(work_id)
    # 0C1: a reply-required message we read stays for us until answered; it is marked read once, like any other.
    done = {one for held in read_marks(discussion["posts"]).values() for one in held}
    marked = [one for one in counts(discussion)["new"] if one in set(message_ids) and one not in done]
    for one in marked:
        name = received_thread(discussion, one)
        authority.post_work_discussion(owner, work=work_id, thread=name, body=read_text(name[len(THREAD_PREFIX):], one),
                                       operation_id=derived(work_id, "mail-read", one))
    return marked


# -- the registry and the instance configuration ------------------------------------------------------------------


CONFIG = os.path.join("config", "mail.json")


def config_path(destination):
    """Where instance `destination` keeps its one mail configuration (`<instance>/config/mail.json`)."""
    return os.path.join(str(destination), CONFIG)


def configured(destination, team_name):
    """Instance `destination`'s mail configuration (`baton.mail-config/1`), or None when mail is not set up."""
    payload = read_file(config_path(destination))
    if payload is None:
        return None
    return check_config(loads(payload, config_path(destination)), team_name)


def registry_path(config, team):
    return os.path.join(config["registry"], team + ".json")


def registry_file(place, team_name):
    """The registry entry at `place` (`check_registry`), or None when absent. Also check-dump's validator of the
    carried part (0F8)."""
    payload = read_file(place)
    return None if payload is None else check_registry(loads(payload, place), team_name)


def registered(config, team, team_name):
    """The registry entry of `team` in `config`'s registry, or None."""
    place = registry_path(config, team)
    held = registry_file(place, team_name)
    if held is None:
        return None
    if held["team"] != team:
        raise MailRefusal(place + " registers team " + held["team"] + ", not " + team)
    return held


def peers(destination, names, team_name):
    """092 M3 (rule D, the launch hold's close exits): what `mail send --to TEAM` would find now -- None when instance
    `destination`'s mail is not set up (or none is known), else {team: whether it is registered} for each name."""
    try:
        config = configured(destination, team_name) if destination else None
    except MailRefusal:
        config = None
    if config is None:
        return None
    found = {}
    for team in names:
        try:
            found[team] = bool(team_name(team)) and registered(config, team, team_name) is not None
        except (MailRefusal, OSError):
            found[team] = False
    return found


def registry_entry(*, team, mailbox, instance, seen_at, team_name):
    """One team's registry entry: where its mailbox is, what it reads and which instance owns it -- exactly
    `REGISTRY_MEMBERS`, never more (Job 0K3: every release on a host reads the shared registry, and one before 12.14.15
    refuses any other member; when the team last read its mail is `last_read_path`'s)."""
    return check_registry({"schema": REGISTRY_SCHEMA, "team": team, "mailbox": mailbox, "reads": list(READS),
                           "instance": instance, "seen_at": seen_at}, team_name)


REGISTRY_MEMBERS = {"schema", "team", "mailbox", "reads", "instance", "seen_at"}
# Job 0K3: the member 12.14.15/16 wrote into the entry (0F8). Read here, never written: the team's next registry
# write rewrites the entry with `REGISTRY_MEMBERS` alone (`registry_bytes` for an import).
LEGACY_LAST_READ = "last_read"


def check_registry(document, team_name):
    if type(document) is not dict or not REGISTRY_MEMBERS <= set(document) <= REGISTRY_MEMBERS | {LEGACY_LAST_READ}:
        raise MailRefusal("a registry entry has exactly schema, team, mailbox, reads, instance, seen_at and optionally "
                          "last_read")
    if document["schema"] != REGISTRY_SCHEMA:
        raise MailRefusal("this build reads registry entries " + REGISTRY_SCHEMA + ", not " + repr(document["schema"]))
    _team(document["team"], "the registered team", team_name)
    for key in ("mailbox", "instance"):
        if type(document[key]) is not str or not os.path.isabs(document[key]):
            raise MailRefusal("the registered " + key + " is an absolute path")
    if type(document["reads"]) is not list or not all(type(one) is str for one in document["reads"]):
        raise MailRefusal("the registered reads is a list of format names")
    if type(document["seen_at"]) is not str:
        raise MailRefusal("the registered seen_at is a time")
    if LEGACY_LAST_READ in document:
        check_instant(document[LEGACY_LAST_READ], "the registered last_read")
    return document


def registry_bytes(payload, what, team_name):
    """Job 0K3: the registry entry PAYLOAD holds (said as WHAT) as this release writes it: checked, and one a
    12.14.15/16 release wrote with `LEGACY_LAST_READ` rewritten without it (`document_bytes`); any other entry is
    PAYLOAD unchanged. Export carries an entry so, and import expects a dump's so (a last read is never carried)."""
    held = check_registry(loads(payload, what), team_name)
    if LEGACY_LAST_READ not in held:
        return payload
    return document_bytes({key: value for key, value in held.items() if key != LEGACY_LAST_READ})


def config_document(*, team, registry, mailbox, project, team_name):
    return check_config({"schema": CONFIG_SCHEMA, "team": team, "registry": registry, "mailbox": mailbox,
                         "project": project}, team_name)


def check_config(document, team_name):
    if type(document) is not dict or set(document) != {"schema", "team", "registry", "mailbox", "project"}:
        raise MailRefusal("the mail configuration has exactly schema, team, registry, mailbox and project")
    if document["schema"] != CONFIG_SCHEMA:
        raise MailRefusal("this build reads mail configuration " + CONFIG_SCHEMA + ", not " + repr(document["schema"]))
    _team(document["team"], "the configured team", team_name)
    for key in ("registry", "mailbox"):
        if type(document[key]) is not str or not os.path.isabs(document[key]):
            raise MailRefusal("the configured " + key + " is an absolute path")
    if type(document["project"]) is not str or not document["project"]:
        raise MailRefusal("the configured project is a project UUID")
    return document


def read_file(path, limit=MAX_DOCUMENT_BYTES):
    """The bytes of the regular file at `path`, opened without following a link, at most `limit`; None when absent."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as failure:
        raise MailRefusal("cannot read " + str(path) + " (" + (failure.strerror or type(failure).__name__) + ")") from None
    with os.fdopen(handle, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise MailRefusal(str(path) + " is not a regular file")
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise MailRefusal(str(path) + " is larger than " + str(limit) + " bytes")
    return payload


def document_bytes(document):
    """THE BYTES of a private mail document as every writer writes it: its canonical form and a newline."""
    return canonical(document) + b"\n"


def write_document(path, document):
    """Replace the private document at `path` (registry entry, configuration) durably and atomically."""
    durable.replace(path, document_bytes(document), mode=0o600, exact_mode=0o600)
    return path


# -- the mailbox -----------------------------------------------------------------------------------------------------


def private(path, what):
    """A held read descriptor of directory `path`, proved private (`provider_policy.home.private_directory`)."""
    from .provider_policy import PolicyRefusal
    from .provider_policy.home import private_directory
    try:
        return private_directory(path)
    except FileNotFoundError:
        raise MailRefusal(what + " " + path + " does not exist") from None
    except (PolicyRefusal, OSError) as failure:
        raise MailRefusal(what + " " + path + " is not a private directory of this user (absolute, reached through "
                          "no link, owned by this user, mode 0700): " + str(failure)) from None


def make_private(path):
    """Make directory `path` and every missing parent, each mode 0700 and durable; an existing one is left as is."""
    path = os.path.abspath(path)
    parent = os.path.dirname(path)
    if parent != path and not os.path.isdir(parent):
        make_private(parent)
    durable.make_directory(path, 0o700)
    return path


def make_mailbox(mailbox):
    """A mailbox and its directories, made where absent, then every one proved private."""
    make_private(mailbox)
    for name in DIRECTORIES:
        durable.make_directory(os.path.join(mailbox, name), 0o700)
    check_mailbox(mailbox, DIRECTORIES)
    return mailbox


def check_mailbox(mailbox, names=(NEW,)):
    """That `mailbox` and its directories `names` are private directories (a maildir), or a refusal."""
    for path, what in [(mailbox, "the mailbox")] + [(os.path.join(mailbox, name), "the mailbox directory")
                                                      for name in names]:
        os.close(private(path, what))
    return mailbox


class Locked(Exception):
    """Another process holds the mailbox lock (`locked(..., wait=False)`)."""


def locked(mailbox, *, wait=True):
    """The mailbox's one intake lock (`<mailbox>/.lock`, an exclusive `flock`), as a held descriptor to close: the
    serving manager and `mail receive` never read `new/` at once, and (09T) a review acceptance holds it while it
    samples and commits its mail cutoff (`job_manager.mail_delivery.at_verdict`), so no message is recorded in
    between. With `wait` False a held lock raises Locked."""
    import fcntl
    fd = os.open(os.path.join(mailbox, ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
    except BlockingIOError:
        os.close(fd)
        raise Locked(mailbox) from None
    except BaseException:
        os.close(fd)
        raise
    return fd


def message_file(message_id):
    return _uuid(message_id, "message_id") + ".json"


def held(mailbox, message_id):
    """(the sender directory, the bytes) of this team's own copy of a message: outgoing/ before sent/; (None, None)."""
    for name in (SENT, OUTGOING):
        payload = read_file(os.path.join(mailbox, name, message_file(message_id)), MAX_ENVELOPE_BYTES)
        if payload is not None:
            return name, payload
    return None, None


def persist_outgoing(mailbox, message_id, payload):
    """Write the sender's copy into `outgoing/` once, BEFORE anything else; an existing copy must be these bytes."""
    fd = private(os.path.join(mailbox, OUTGOING), "the mailbox directory")
    try:
        try:
            durable.create(message_file(message_id), payload, mode=0o600, directory=fd, exact_mode=0o600)
        except FileExistsError:
            pass
    finally:
        os.close(fd)
    if read_file(os.path.join(mailbox, OUTGOING, message_file(message_id)), MAX_ENVELOPE_BYTES) != payload:
        raise MailRefusal("the copy of message " + message_id + " in outgoing/ holds other bytes; nothing was published")
    return OUTGOING


def discard_outgoing(mailbox, message_id):
    """Remove this team's copy from outgoing/ when its message was never recorded, so nothing publishes it."""
    fd = private(os.path.join(mailbox, OUTGOING), "the mailbox directory")
    try:
        try:
            os.unlink(message_file(message_id), dir_fd=fd)
        except FileNotFoundError:
            return False
        durable.sync_directory(fd)
        return True
    finally:
        os.close(fd)


def publish(mailbox, message_id, payload):
    """Publish `payload` into the receiving `mailbox`'s new/ ONCE. True when published now; False when the name was
    already there (an earlier run published it)."""
    fd = private(os.path.join(mailbox, NEW), "the receiving mailbox directory")
    try:
        durable.create(message_file(message_id), payload, mode=0o600, directory=fd, exact_mode=0o600)
        return True
    except FileExistsError:
        return False
    finally:
        os.close(fd)


def _move(mailbox, source, target, message_id):
    """THE ONE MAILBOX MOVE: `<source>/<id>.json` to `<target>/`, both directories proved private. False when the
    source holds no such file (already moved)."""
    held = private(os.path.join(mailbox, source), "the mailbox directory")
    try:
        into = private(os.path.join(mailbox, target), "the mailbox directory")
        try:
            name = message_file(message_id)
            try:
                durable.move(name, name, source_directory=held, target_directory=into)
            except FileNotFoundError:
                return False
            return True
        finally:
            os.close(into)
    finally:
        os.close(held)


def settle(mailbox, message_id, target, reason=None):
    """092 M2, the receiver: move `new/<id>.json` to `target` (done/ or bad/) once; a bad one first gets its
    `<id>.reason`. Already moved is the same answer."""
    if target == BAD and reason is not None:
        fd = private(os.path.join(mailbox, BAD), "the mailbox directory")
        try:
            try:
                durable.create(_uuid(message_id, "message_id") + ".reason", (reason.rstrip("\n") + "\n").encode("utf-8"),
                               mode=0o600, directory=fd, exact_mode=0o600)
            except FileExistsError:
                pass
        finally:
            os.close(fd)
    _move(mailbox, NEW, target, message_id)
    return target


def settle_sent(mailbox, message_id):
    """Move the sender's copy from outgoing/ to sent/ (publication confirmed); already moved is the same answer."""
    if not _move(mailbox, OUTGOING, SENT, message_id) and held(mailbox, message_id)[0] != SENT:
        raise MailRefusal("message " + message_id + " is in neither outgoing/ nor sent/")
    return SENT


# -- receipt and AWAY (0G9, owner 2026-12-27) -------------------------------------------------------------------------
# A sender tells "sent" (published into the receiver's new/) from "received" (the receiver's intake took it out of
# new/) by where the receiver's mailbox holds the message, read by name alone (no envelope of theirs is opened).
RECEIVED, NOT_RECEIVED, REFUSED, RECEIPT_UNKNOWN = ("received", "not received yet", "refused by the receiver as bad",
                                                    "receipt unknown: the receiver's mailbox holds no such message")
# done/ and bad/ first: a send's recovery may publish again a message the receiver already took (review r1 #2), and a
# copy in done/ or bad/ is the receiver's answer whatever new/ holds since.
RECEIPT = ((DONE, RECEIVED), (BAD, REFUSED), (NEW, NOT_RECEIVED))
# A reply-required message not received this long after its publication is named by the sender's status.
UNRECEIVED_SECONDS = 600
# 0F8 (owner 2026-12-27): a team's presence as every sender sees it, in the mail root every team shares: its AWAY
# notice (`mail away`), one versioned document `away.json` in the root of its mailbox (`away_path`), and when it last
# read its mail, one versioned record `last-read` beside it (`last_read_path`; Job 0K3: never in the shared registry
# entry, which every release on a host reads). Every sender reads both from there (the registry entry, then the
# mailbox it names), never through the instance, so a copy moved aside or imported elsewhere changes neither.
# `instance export` carries the notice beside the instance (`tools.instance_export._beside`); `instance import` writes
# it only where it is absent. The last read is never carried (owner 2026-12-29): after a move it shows again at the
# team's next read. Every time is absolute UTC (`check_instant`); an age is computed only where it is shown.
AWAY = "away.json"
AWAY_SCHEMA = "baton.mail-away/1"
AWAY_REQUIRED, AWAY_OPTIONAL = {"schema", "message", "set_at", "set_by"}, {"until"}
MAX_AWAY_BYTES = 4096
# Why a team is AWAY (`tools/mail_command.away_causes`, THE one classification): its manager is not running, and/or
# it set an AWAY notice; both are kept.
AWAY_STOPPED, AWAY_DECLARED = "manager-stopped", "declared"
AWAY_STATES = (AWAY_STOPPED, AWAY_DECLARED)


def receipt(mailbox, message_id):
    """0G9: the receipt of message `message_id` in the RECEIVING `mailbox` (`RECEIPT`: still in its new/, taken into
    done/, or set aside in bad/), from the names alone; RECEIPT_UNKNOWN when none holds it."""
    name = message_file(message_id)
    return next((said for directory, said in RECEIPT if os.path.lexists(os.path.join(mailbox, directory, name))),
                RECEIPT_UNKNOWN)


def written_at(mailbox, directory, message_id):
    """THE AGE of one mailbox entry: when message `message_id` was written into `directory` of `mailbox` (its file's
    modification time, seconds since the epoch; a move keeps it), or None when that directory no longer holds it.
    0G9: in a receiver's new/, when it was published there; intake's outgoing/ settling reads it too."""
    try:
        return os.lstat(os.path.join(mailbox, directory, message_file(message_id))).st_mtime
    except FileNotFoundError:
        return None


def check_instant(value, what):
    """0F8: a durable UTC instant -- the frozen grammar and a real calendar moment (no 30 February) -- by THE ONE
    check (`worker_manager.boundaries.instant`), its refusal said as a MailRefusal."""
    from .contracts import ContractRefusal
    from .worker_manager.boundaries import instant
    try:
        return instant(value, what)
    except ContractRefusal as failure:
        raise MailRefusal(str(failure)) from None


def utc_instant(text):
    """0F8 `mail away --until WHEN`: an absolute time with its zone (`2026-12-29T08:00Z`, `2026-12-29T09:00+01:00`) as
    a durable UTC instant (`authority.identity.timestamp_text`); a time without its zone is refused, never read as
    local."""
    from datetime import datetime
    from .authority.identity import timestamp_text
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        moment = None
    if moment is None or moment.utcoffset() is None:
        raise MailRefusal("--until is " + repr(text) + "; it is an absolute time with its zone, e.g. 2026-12-29T08:00Z")
    return check_instant(timestamp_text(moment), "--until")


def away_document(*, message, set_at, set_by, team_name, until=None):
    """0F8: a team's AWAY notice (`mail away --message`): its free text verbatim -- whatever the team wants senders to
    find (who to ask instead, when it is back, what is running, links) -- when and by which team it was set, and
    optionally until when."""
    if (type(message) is not str or not _text(message) or not message.strip()
            or len(message.encode("utf-8")) > MAX_AWAY_BYTES):
        raise MailRefusal("an AWAY message is nonblank UTF-8 text of at most " + str(MAX_AWAY_BYTES) + " bytes")
    return {"schema": AWAY_SCHEMA, "message": message, "set_at": check_instant(set_at, "an AWAY notice's set_at"),
            "set_by": _team(set_by, "an AWAY notice's set_by", team_name),
            **({} if until is None else {"until": check_instant(until, "an AWAY notice's until")})}


def away_path(mailbox):
    """0F8: where the team owning `mailbox` keeps its AWAY notice: `<mailbox>/away.json`."""
    return os.path.join(str(mailbox), AWAY)


def read_away(place, team_name):
    """0F8: the AWAY notice at `place` (`away_document`), or None when absent; another schema (an unknown version) or a
    malformed one refuses (MailRefusal naming the file). Also check-dump's validator of the carried part."""
    payload = read_file(place)
    if payload is None:
        return None
    held = loads(payload, place)
    try:
        if held.get("schema") != AWAY_SCHEMA:
            raise MailRefusal("this build reads " + AWAY_SCHEMA + ", not " + repr(held.get("schema")))
        if not AWAY_REQUIRED <= set(held) <= AWAY_REQUIRED | AWAY_OPTIONAL:
            raise MailRefusal("an AWAY notice has exactly schema, message, set_at, set_by and optionally until")
        return away_document(message=held["message"], set_at=held["set_at"], set_by=held["set_by"],
                             until=held.get("until"), team_name=team_name)
    except MailRefusal as failure:
        raise MailRefusal(place + ": " + str(failure)) from None


def declared_away(mailbox, team_name):
    """0F8: the AWAY notice of the team owning `mailbox` (`read_away`), or None."""
    return read_away(away_path(mailbox), team_name)


# Job 0K3: a name no registry listing takes as an entry (every release lists only `*.json` there), so even a mailbox
# set up as the registry directory itself never turns it into a team's entry.
LAST_READ = "last-read"
LAST_READ_SCHEMA = "baton.mail-last-read/1"


def last_read_path(mailbox):
    """Job 0K3: where the team owning `mailbox` records when it last read its mail: `<mailbox>/last-read`."""
    return os.path.join(str(mailbox), LAST_READ)


def last_read(mailbox, entry=None):
    """Job 0K3: when the team owning `mailbox` last read its mail (`last_read_path`, read by `read_file` and `loads`),
    else the member a 12.14.15/16 entry still holds until it is rewritten (`LEGACY_LAST_READ` of registry `entry`),
    else None; another version or a malformed record refuses (MailRefusal naming the file)."""
    place = last_read_path(mailbox)
    payload = read_file(place)
    if payload is None:
        return (entry or {}).get(LEGACY_LAST_READ)
    held = loads(payload, place)
    if held.get("schema") != LAST_READ_SCHEMA or set(held) != {"schema", "last_read"}:
        raise MailRefusal(place + ": this build reads " + LAST_READ_SCHEMA + " with exactly schema and last_read")
    try:
        return check_instant(held["last_read"], "the recorded last_read")
    except MailRefusal as failure:
        raise MailRefusal(place + ": " + str(failure)) from None


def record_last_read(mailbox, when):
    """Job 0K3: record that the team owning `mailbox` read its mail at `when` (`last_read_path`, `write_document`)."""
    return write_document(last_read_path(mailbox), {"schema": LAST_READ_SCHEMA,
                                                    "last_read": check_instant(when, "the recorded last_read")})


def entries(mailbox, name):
    """The message ids in one mailbox directory, sorted, staging names and other entries skipped."""
    fd = private(os.path.join(mailbox, name), "the mailbox directory")
    try:
        names = os.listdir(fd)
    finally:
        os.close(fd)
    return sorted(one[:-5] for one in names if not durable.is_staging(one) and one.endswith(".json") and is_uuid(one[:-5]))
