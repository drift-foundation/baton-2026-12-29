"""0AX (Drift 2026-12-25, owner approved): `status --until-change [--timeout S]`, THE supported way to wait for change.

A copilot waits here instead of scraping the human status text. It reads what the TUI reads (`job_status.source`:
the publisher's published snapshot, a live read only when no publisher runs) and takes every word from the views'
own model -- the Jobs-list rows (`job_tui.view_of`) and their status word (`job_tui._row_status`, the model's word without the TUI's spelling) -- never a second
derivation. It takes a baseline, then polls until any of:

- mail for us appears or rises (the instance's `mail.for_us`, a Job's `mail.new`);
- a Job appears or disappears;
- a Job's status word, phase or route changes (a detail-only change -- a PARKED Job's reason -- is not one);
- 0G9: a mail attention line appears (`work_views.mail_alerts`: this team AWAY, or a reply-required message of ours
  another team has not received).

0G9 (owner 2026-12-27): a wait never waits silently on mail that cannot come. While this instance's own manager is
not running (`work_views.receiving_stopped`) nothing is received, so the baseline itself says so and the wait ends at
once (exit 0), its line naming why; status prints the exits (start the instance, or `mail receive`).

Every change is one line (`0AB: QUEUED -> IN PROGRESS`, `0AC: mail new 0 -> 1`, `for us 0 -> 2`), or with `--json`
one document `{"changes": [...]}`. Exit codes: 0 a change, 3 the timeout passed with none, 2 a reading was
unreadable (`Unreadable`, refused by the caller with its exit)."""
import argparse
import json
import math
import time

from tools import job_tui, job_viewer
from baton_v12.job_manager import work_views

CHANGED, TIMEOUT = 0, 3
POLL_SECONDS = 2.0


class Unreadable(Exception):
    """A reading this wait cannot compare: no document, or one the views refuse."""


def seconds(text):
    """`--timeout S`: a finite number of seconds above 0 (an infinite one would be an unlimited wait said otherwise)."""
    try:
        held = float(text)
    except ValueError:
        held = math.nan
    if not (math.isfinite(held) and held > 0):
        raise argparse.ArgumentTypeError("a finite number of seconds above 0, such as 600; omit --timeout to wait without limit")
    return held


def facts(snapshot, project=None, archive="visible", for_us=False):
    """`({job: {name, status, phase, route, mail_new}}, for_us, alerts)` of one reading, from the TUI's own rows;
    `for_us` keeps only the Jobs with new mail for us (`work_views.select_for_us`, as `status --for-us`); 0G9: `alerts`
    the instance's mail attention lines (`work_views.mail_alerts`), and whether its manager receives nothing."""
    document = snapshot.document or {}
    if (document.get("work_read") or {}).get("state") == "unavailable":
        # A Job catalog not read is not an empty one: every Job would seem to disappear.
        raise Unreadable("the Jobs were not read: " + work_views.availability(document))
    if for_us:
        snapshot = job_viewer.Snapshot(work_views.select_for_us(document), received_at=snapshot.received_at)
    view = job_tui.view_of(snapshot, project, archive)
    if view.failure is not None:
        raise Unreadable(view.failure)
    works = work_views.works_by_id(document)
    rows = {}
    for one in view.jobs:
        _, seen, record = one
        identity = job_tui.job_identity(one)
        work = works.get(identity) or {}
        mail = work_views.mail_of(work) or {}
        # 0EY: a row's mail `total` and its replies `owed` too, and its current Run's stable facts -- the model's
        # progress cell (`host/impl` -> `host` while the word stays HOST), each stage's kind and raw state, and
        # (review r3) each host phase's name and raw state, never an observation time -- for `published`; `changes`
        # compares only the fields it names.
        run = seen.get("kind") != "work"
        stages = [[stage.get("kind"), stage.get("state")] for stage in (record.get("stages") or ()) if isinstance(stage, dict)] \
            if run else []
        host = record.get("host") if run and isinstance(record.get("host"), dict) else {}
        host_phases = [[one.get("phase"), one.get("state")] for one in host.get("phases") or () if isinstance(one, dict)]
        rows[identity] = dict(name=str(seen.get("work_display") or work.get("display_id") or identity),
                              status=job_tui._row_status(record, seen, spelled=False)[0], phase=work.get("phase"), route=work.get("route"),
                              mail_new=mail.get("new") or 0, mail_total=mail.get("total") or 0, owed=len(work_views.replies_owed(mail)),
                              progress=seen.get("progress"), stages=stages, host_phases=host_phases)
    mail = document.get("mail")
    if mail is not None and not isinstance(mail, dict):
        raise Unreadable("the instance mail member is " + type(mail).__name__ + ", not a document")
    return rows, (mail or {}).get("for_us"), tuple(work_views.mail_alerts(mail)), work_views.receiving_stopped(mail)


def published(document, archive="visible"):
    """0EY (owner 2026-12-27): THE WATCH FACTS `status --json` prints as its `watch` member, so a watcher built on the
    public JSON alone (the shipped utility `utils/baton-watch`) reads every word this wait compares, never deriving one:
    `{rows: [{id, name, status, phase, route, mail_new, mail_total, owed, progress, stages, host_phases}], for_us, alerts,
    receiving_stopped}` from
    `facts` (the Jobs-list rows in their order, each Job's model status word), or `{unreadable: why}`."""
    try:
        rows, for_us, alerts, stopped = facts(job_viewer.Snapshot(document, received_at=0.0), archive=archive)
    except Unreadable as exc:
        return dict(unreadable=str(exc))
    return dict(rows=[dict(row, id=identity) for identity, row in rows.items()], for_us=for_us, alerts=list(alerts),
                receiving_stopped=stopped)


def _rose(before, after):
    return isinstance(after, int) and after > (before if isinstance(before, int) else 0)


def changes(before, after):
    """Every change between two `facts`, in the later reading's Job order (gone Jobs after)."""
    (old, old_us, old_alerts, _), (new, new_us, new_alerts, _) = before, after
    found = []
    if _rose(old_us, new_us):
        found.append(dict(job=None, what="for_us", before=old_us, after=new_us))
    found.extend(dict(job=None, what="mail", before=None, after=one) for one in new_alerts if one not in old_alerts)
    for job, now in new.items():
        was = old.get(job)
        if was is None:
            found.append(dict(job=now["name"], what="appeared", before=None, after=now["status"]))
            was = dict(mail_new=0)       # a new Job holding new mail says that too
        for what in ("status", "phase", "route"):
            if what in was and was[what] != now[what]:
                found.append(dict(job=now["name"], what=what, before=was[what], after=now[what]))
        if _rose(was["mail_new"], now["mail_new"]):
            found.append(dict(job=now["name"], what="mail_new", before=was["mail_new"], after=now["mail_new"]))
    found.extend(dict(job=was["name"], what="disappeared", before=was["status"], after=None)
                 for job, was in old.items() if job not in new)
    return found


def line(change):
    """One change as the one line it prints."""
    what, before, after = change["what"], change["before"], change["after"]
    if what == "for_us":
        return "for us %s -> %s" % (before if before is not None else "unknown", after)
    if what == "mail":
        return "mail: " + after
    if what == "appeared":
        return change["job"] + ": appeared (" + str(after) + ")"
    if what == "disappeared":
        return change["job"] + ": no longer listed (was " + str(before) + ")"
    label = {"status": "", "phase": "phase ", "route": "route ", "mail_new": "mail new "}[what]
    return change["job"] + ": " + label + str(before) + " -> " + str(after)


def _read(viewer, deadline, clock, **chosen):
    """One reading through the viewers' own refresh (`job_viewer.JobViewer.refresh`: every read failure becomes a
    disconnected snapshot naming it), as `facts`; None when it ended after `deadline` -- expiry takes precedence over
    a late reading and over its failure -- and a failure in time is `Unreadable`."""
    taken = viewer.refresh()
    if deadline is not None and clock() > deadline:
        return None
    if not taken.connected:
        raise Unreadable(str(taken.failure))
    return facts(taken, **chosen)


def _timed_out(timeout, as_json, stream):
    if as_json:
        print(json.dumps({"changes": [], "timeout_seconds": timeout}, sort_keys=True), file=stream)
    else:
        print("no change in %g s" % timeout, file=stream)
    return TIMEOUT


def _said(found, as_json, stream):
    if as_json:
        print(json.dumps({"changes": found}, sort_keys=True), file=stream)
    else:
        for one in found:
            print(line(one), file=stream)
    return CHANGED


def wait(source, *, timeout=None, as_json=False, project=None, archive="visible", for_us=False, stream=None,
         clock=time.monotonic, sleep=time.sleep, interval=None):
    """Block until the first change after the baseline; print it and return `CHANGED`, else `TIMEOUT` once
    `timeout` seconds (None: no limit) pass -- a reading or failure that ends after the deadline is not looked at. `Unreadable`
    propagates for the caller's refusal (exit 2)."""
    interval = POLL_SECONDS if interval is None else interval
    viewer = job_viewer.JobViewer(source, clock=clock, interval=interval, sleeper=sleep)
    chosen = dict(project=project, archive=archive, for_us=for_us)
    deadline = None if timeout is None else clock() + timeout
    # The last reading starts a tenth of a poll (or of a shorter wait) before the deadline, so a wait shorter than
    # one poll still looks once, and that reading can end in time.
    final = None if deadline is None else deadline - min(interval, timeout) / 10
    # 0C6: a poll whose source names the same publication as the last reading (`mark`, the published file's change
    # token) reads nothing -- the same document tells the same facts; a source without one (a live read) reads every poll.
    marking = getattr(source, "mark", None) or (lambda: None)
    mark = marking()
    held = _read(viewer, deadline, clock, **chosen)
    if held is not None and held[3]:
        # 0G9: nothing is received while this instance's manager is not running: say so now, never wait silently.
        return _said([dict(job=None, what="mail", before=None, after=one) for one in held[2]], as_json, stream)
    while held is not None:
        if deadline is None:
            sleep(interval)
        else:
            at = clock()
            if at >= final:
                sleep(max(0.0, deadline - at))
                break
            sleep(min(interval, final - at))
        seen = marking()
        if seen is not None and seen == mark:
            continue
        mark = seen
        now = _read(viewer, deadline, clock, **chosen)
        if now is None:
            break
        found = changes(held, now)
        if found:
            return _said(found, as_json, stream)
        # A mail count that fell (answered) moves the baseline, so the next rise is a change.
        held = now
    return _timed_out(timeout, as_json, stream)
