#!/usr/bin/env python3
"""Content-refusal fallback: a Baton UTILITY (Job 0EZ), shipped beside the release in `utils/`.

    python3 utils/content_refusal_fallback.py --stack <distro>/baton-v12-stack
        --instance <instance.json> --provider claude [--run R] [--phase P] [--dry-run]

For every attempt held for the owner whose provider refused the content (status JSON: the stage's
`runtime.provider_failure` is "content refusal"), it runs that attempt's own exits from the same JSON
(`job_rows[].next_actions`): `Settle` when it is offered, then `Start` on the provider you name.
Any other held attempt is not touched: its provider's last error (or the owner act's reason) is printed
and it is left for a person. A provider the scheduler excludes for that phase under the Run's required provider diversity
(status JSON: the stage's `provider_exclusion`) is held and said so before anything runs; a Start that Baton refuses
leaves the phase held and prints Baton's refusal.

Utility rules (owner 2026-12-27): it reads and runs only supported public commands (`status --json`, the
exits that JSON names), imports nothing of Baton, and keys on typed fields, never on prose or logs.
Request ids are derived from the attempt, so running it again replays instead of acting twice.

Exit status: 0 nothing was left for a person; 1 something was (printed); 2 status could not be read.
"""
import argparse
import json
import shlex
import subprocess
import sys
import uuid

CONTENT_REFUSAL = "content refusal"
OTHER_PROVIDER, INSTANCE, REQUEST = "<other-provider>", "<instance>", "<stable-operation-id>"
TIMEOUT = 1800


def held_stages(document):
    """(run, stage, exits, reasons) of every stage an owner act holds, in status order: the act's exits are the
    `next_actions` marked `act` with their `exit`, joined to the acting Run's stage by its raw `stage_id`. An active Job
    whose acting Run this read does not hold is yielded with stage None and the row's reason: nothing of it can be
    judged, which is never "nothing held"."""
    runs = {run.get("job_id"): run for run in document.get("jobs") or () if isinstance(run, dict)}
    for row in document.get("job_rows") or ():
        acting = (row.get("acting_run") or {}).get("job_id")
        run = runs.get(acting)
        if run is None:
            if row.get("job_word") == "ACTIVE":
                yield {"job_id": acting}, None, [], [row.get("run_reason") or "its acting Run is not in this read"]
            continue
        acts = {}
        for action in row.get("next_actions") or ():
            if action.get("act") is True and isinstance(action.get("exit"), dict) and action.get("stage_id") is not None:
                exits, reasons = acts.setdefault(action["stage_id"], ([], []))
                exits.append(action["exit"])
                if action.get("reason") and action["reason"] not in reasons:
                    reasons.append(action["reason"])
        for stage in run.get("stages") or ():
            if stage.get("stage_id") in acts:
                yield (run, stage, *acts[stage["stage_id"]])


def filled(exit, stack, instance, request, provider):
    """EXIT's argv with its named blanks (`fill`) filled and the installed executable first, or None when it
    names a blank this utility does not fill."""
    values = {INSTANCE: instance, REQUEST: request, OTHER_PROVIDER: provider}
    blanks = exit.get("fill") or []
    if any(blank not in values for blank in blanks) or not isinstance(exit.get("command"), list) or not exit["command"]:
        return None
    return [stack] + [values.get(word, word) if word in blanks else word for word in exit["command"][1:]]


# What a command's receipt must say before the next step: the settlement of exactly this attempt (its committed
# receipt names it), and the Start's admission (`admitted_at`). A pending answer (`state: pending`) is neither.
CONFIRMED = {"Settle": lambda said, attempt: said.get("attempt_id") == attempt and bool(said.get("operation_id")),
             "Start": lambda said, attempt: bool(said.get("admitted_at"))}


def receipt(text):
    """The JSON object a command printed as its receipt, or {}."""
    try:
        said = json.loads(text)
    except ValueError:
        return {}
    return said if isinstance(said, dict) else {}


def operand(argv, flag):
    """The word after FLAG in ARGV, once; None when FLAG is absent, repeated or last."""
    found = [index for index, word in enumerate(argv) if word == flag]
    return argv[found[0] + 1] if len(found) == 1 and found[0] + 1 < len(argv) else None


def last_error(stack, stage, reasons):
    """The provider's own last error and where its raw output is read, else the owner act's reason."""
    runtime = stage.get("runtime") or {}
    detail = runtime.get("provider_failure_detail") or {}
    if runtime.get("provider_failure"):
        said = "provider failure: %s (%s): %s" % (runtime["provider_failure"], detail.get("provider") or "unknown provider",
                                                 detail.get("message") or "no message recorded")
        raw = detail.get("raw_error")
        return said + ("\n    raw error: " + shlex.join([stack, *raw]) if isinstance(raw, list) and raw else "")
    return "; ".join(reasons) or "held for the owner"


def request_id(label, attempt, provider):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "baton-utils:content-refusal-fallback:%s:%s:%s" % (label, attempt, provider)))


def fallback(stack, instance, stage, exits, provider, *, dry_run, out):
    """Settle STAGE's refused attempt (when offered) and Start its phase on PROVIDER; True when done."""
    attempt = stage.get("attempt_id")
    runtime = stage.get("runtime") or {}
    refused_by = (runtime.get("provider_failure_detail") or {}).get("provider")
    if refused_by == provider:
        print("  held: %s itself refused this content; name another provider" % provider, file=out)
        return False
    # The scheduler's own exclusion of this phase, as status publishes it (`provider_exclusion`); never recomputed here.
    exclusion = stage.get("provider_exclusion") or {}
    if provider in (exclusion.get("providers") or ()):
        print("  held: required provider diversity: the scheduler excludes every %s worker of this phase (%s; %s: %s); "
              "name another provider" % (provider, exclusion.get("filter"), exclusion.get("direction"),
                                         ", ".join(exclusion.get("workers") or ())), file=out)
        return False
    by_label = {}
    for one in exits:
        by_label.setdefault(one.get("label"), []).append(one)
    start = [one for one in by_label.get("Start", ()) if OTHER_PROVIDER in (one.get("fill") or ())]
    settle = by_label.get("Settle", [])
    if len(start) != 1:
        print("  held: status offers no Start on another provider yet (%s); run this again once it does"
              % ("; ".join(one.get("text", "") for one in exits) or "no exits"), file=out)
        return False
    steps = []
    # Exactly these two commands: the Settle of the refused attempt itself, and the Start on PROVIDER.
    for one, verb, flag, value in [(one, "settle-attempt", "--attempt", attempt) for one in settle[:1]] + [
            (start[0], "start-phase", "--provider", provider)]:
        argv = filled(one, stack, instance, request_id(one["label"], attempt, provider), provider)
        if argv is None or argv[1:3] != ["run", verb] or operand(argv, flag) != value:
            print("  held: its %s exit is not one this utility runs: %s" % (one.get("label"), json.dumps(one)), file=out)
            return False
        steps.append((one["label"], argv))
    for label, argv in steps:
        print("  %s: %s" % ("would run" if dry_run else label, shlex.join(argv)), file=out)
        if dry_run:
            continue
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as failure:
            print("  held: %s did not complete (%s); run this again to replay it" % (label, failure), file=out)
            return False
        if done.returncode != 0:
            print("  held: %s refused (exit %d); Baton said:" % (label, done.returncode), file=out)
            for line in (done.stderr + done.stdout).strip().splitlines():
                print("    " + line, file=out)
            return False
        said = receipt(done.stdout)
        if said.get("state") == "pending":
            print("  pending: the serving manager has not answered this %s yet; run this again (its request id replays "
                  "it and reads its receipt)" % label, file=out)
            return False
        if not CONFIRMED[label](said, attempt):
            print("  held: %s answered no receipt this utility recognises: %s" % (label, done.stdout.strip()), file=out)
            return False
    if not dry_run:
        print("  started %s on %s" % (stage.get("kind") or stage.get("stage_id"), provider), file=out)
    return True


def main(argv=None, out=sys.stdout):
    parser = argparse.ArgumentParser(prog="content_refusal_fallback.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stack", required=True, help="the installed baton-v12-stack executable")
    parser.add_argument("--instance", required=True, help="the instance.json of the instance to act on")
    parser.add_argument("--provider", required=True, help="the provider a content-refused phase is started on (e.g. claude)")
    parser.add_argument("--run", help="only this Run")
    parser.add_argument("--phase", help="only this phase (its kind, e.g. review)")
    parser.add_argument("--dry-run", action="store_true", help="print the commands, run none")
    args = parser.parse_args(argv)
    try:
        read = subprocess.run([args.stack, "status", "--instance", args.instance, "--json"], capture_output=True,
                              text=True, timeout=TIMEOUT)
        document = json.loads(read.stdout) if read.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError) as failure:
        read, document = failure, None
    if not isinstance(document, dict):
        print("status --json could not be read: %s" % (str(getattr(read, "stderr", "") or read).strip()), file=out)
        return 2
    projection = document.get("job_projection") or {}
    if projection.get("state") == "unavailable":
        # Review r1 EDGE: with no Job projection there are no Job rows, so nothing held can be seen: never "nothing held".
        print("status --json has no Job projection (%s); nothing can be judged" % projection.get("reason"), file=out)
        return 2
    left = 0
    for run, stage, exits, reasons in held_stages(document):
        if (args.run and run.get("job_id") != args.run) or (args.phase and stage is not None and stage.get("kind") != args.phase):
            continue
        if stage is None:
            print("Run %s: not in this read (%s); nothing of it can be judged" % (run.get("job_id"), "; ".join(reasons)), file=out)
            left += 1
            continue
        print("Run %s phase %s attempt %s:" % (run.get("job_id"), stage.get("kind") or stage.get("stage_id"),
                                                 stage.get("attempt_id")), file=out)
        if (stage.get("runtime") or {}).get("provider_failure") == CONTENT_REFUSAL:
            print("  " + last_error(args.stack, stage, reasons), file=out)
            left += not fallback(args.stack, args.instance, stage, exits, args.provider, dry_run=args.dry_run, out=out)
        else:
            print("  not a content refusal; left for a person:\n  " + last_error(args.stack, stage, reasons), file=out)
            left += 1
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
