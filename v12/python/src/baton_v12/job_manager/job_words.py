"""085 (owner 2026-12-20, finding D46): THE ONE argv words of the Job commands that redo a Job's work.

`job replace-run` reruns the same text, acceptance and source (DESIGN JR-2) and `job schedule` starts only a Job
with no Run, so new text or a newer base after a cancelled or failed Run is a new Job that says "supersedes <old
id>", the old one then finished naming it: the supported path, not a workaround (docs/STACK.md, "Redo work in a new Job").

Each builder returns the words after the installed executable, `--instance` included, so a printed command acts on
the instance that refused. `successor_exits` carries them as structured exits (`label`, argv `command`, `text`,
`fill`) for the installed refusal printer (`tools.command_errors.exit_lines`); nothing here writes a command into
prose.
"""
from .. import command_line
from ..exits import exit as _exit, refusal as _refusal
# `job cancel J --run R` and (J10) `job replace-run J --expect-run R`, defined with the status words so the
# dependency-free status model names them too (0BB).
from ..status_words import cancel_run, replace_run  # noqa: F401

# `job finish --message` closes the old Job satisfied-elsewhere with this rationale, so it names its successor.
SUPERSEDED = "Superseded by <new-job>"
SUCCESSOR = ('new text or a newer base is a new Job: create one that says "supersedes <old id>", then finish this Job naming it '
             '(docs/STACK.md, "Redo work in a new Job"); `job replace-run` reruns only the same text, acceptance '
             'and source')



def candidate(job, selector, *, diff=None, checkout=None, run=None, draft=False, latest=False):
    """`job candidate J --diff FILE | --checkout DIR [--run R] [--draft | --latest]`: write the accepted (DRAFT: the
    latest unaccepted; LATEST: the Run's latest retained work, 0EW) candidate as a diff or a working copy."""
    output = ["--checkout", checkout] if checkout is not None else ["--diff", diff]
    return ["job", "candidate", job, "--instance", selector, *output, *(["--run", run] if run else []),
            *(["--draft"] if draft else ["--latest"] if latest else [])]


def finish(job, selector, *, message):
    """`job finish J --message TEXT`: record the Job's outcome and close it (every Run terminal; 0G0: never archives)."""
    return ["job", "finish", job, "--instance", selector, "--message", message]


def create(selector, *, title, objective, request, project=None):
    """`job create`: one parked Job (under PROJECT when given)."""
    return ["job", "create", "--instance", selector, *(["--project", project] if project else []), "--title", title,
            "--objective", objective, "--request-id", request]


def open_host_run(job, selector, *, request, statement, phase="implementation"):
    """`job open-host-run J`: a MANUAL host Run for Job J with PHASE started (SCH-2h); dispatches no worker."""
    return ["job", "open-host-run", job, "--instance", selector, "--request-id", request, "--statement", statement, "--phase", phase]


def handover_exits(job, run, selector, *, head, place, project=None):
    """0EW (owner rescope 2026-12-27): what follows writing Run `run`'s latest retained work HEAD of Job `job` to PLACE
    by hand -- the D46 successor path (`successor_exits`) for work continued on the host, in working order: create the
    owner's new Job naming `job` (in PROJECT, `job`'s own), open its MANUAL host Run, and once the change is on main
    finish the new Job on its commit; THEN complete the held Run and finish `job` naming the new Job. Existing commands
    only; `<placeholder>`s are declared as `fill`."""
    from .job_archive import STEPS
    one = word_exit
    return [one("create", create(selector, title="Continue " + job + " by hand",
                                 objective="Continue Job " + job + " by hand from " + head + " (" + place + "); supersedes " + job,
                                 request="<new-uuid>", project=project),
                "create your Job for the work you continue by hand; it names " + job),
            one("host-run", open_host_run("<new-job>", selector, request="<new-uuid>",
                                          statement="Continue " + job + " by hand from " + head),
                "open its host Run: no worker, no network; the work is yours"),
            one("integrate", ["job", "finish", "<new-job>", "--instance", selector, "--commit", "<commit>", "--repository", "<repository>"],
                "once your change is committed on main, finish your Job on that commit (the repository where main lives)"),
            one("complete", command_line.filled(STEPS["complete"], job=job, run=run, instance=selector),
                "then end the held Run " + run + " of " + job + " (message: continued by hand in your Job)"),
            one("finish", finish(job, selector, message=SUPERSEDED),
                "and finish " + job + ": it closes satisfied-elsewhere naming your Job")]


def word_exit(label, words, text, argv=command_line.argv):
    """THE ONE exit of an installed command's WORDS (`baton_v12.exits.exit`): its argv, and its `<placeholder>` words
    as `fill`, so a reader prints it as a template, never as runnable as shown. `argv` makes the argv of the words
    (default: this installed command's; 0BB: a deploy names the instance's own installed runtime)."""
    return _exit(label, argv(words), text, command_line.fill_of(words))


def ending_exit(job, run, selector, *, cancelled):
    """0BF: the first exit toward Run `run` having ENDED: cancel it -- or, already cancelled, follow that cancellation
    until its cleanup is complete (never a second cancel)."""
    if cancelled:
        from .job_archive import STEPS
        return word_exit("follow", command_line.filled(STEPS["cancel_status"], job=job, run=run, instance=selector),
                         "follow Run " + run + "'s cancellation until its cleanup is complete")
    return word_exit("cancel", cancel_run(job, run, selector, reason="<reason>"), "cancel Run " + run + " first")


# 0DM `job set-resources`, defined with the status words (0DF) so the status model's memory-kill exit names it too.
from ..status_words import set_resources  # noqa: E402,F401


def worker_caps(worker_id, selector, *, caps=None, cpus=None, memory=None):
    """099 / 0DM: `pool set-resources W --cpus N --memory SIZE --instance I` (a stopped instance): the members of
    `caps` (possibly partial: a flag left out keeps that cap) spelled exactly, else the words typed, else `<cpus>` /
    `<size>`."""
    if caps is not None:
        from .worker_resources import cpus_word
        named = [*(["--cpus", cpus_word(caps["cpu_millis"])] if "cpu_millis" in caps else []),
                 *(["--memory", str(caps["memory_bytes"])] if "memory_bytes" in caps else [])]
    else:
        named = ["--cpus", cpus or "<cpus>", "--memory", memory or "<size>"]
    return ["pool", "set-resources", worker_id, *named, "--instance", selector]


def caps_exits(caps, selector, *, lower=None, lane=()):
    """0DM: the exits of a phase's caps CAPS that no eligible worker holds: raise one worker's (`worker_caps`) or ask
    for less (LOWER, the asking command's words with lower caps to fill, else in prose). The worker to raise is the
    one of LANE (each eligible worker's OWN caps, never a lane ceiling; `worker_resources.lane_entry`, by its worker id)
    short of CAPS in the fewest members, its real caps shown -- 0DQ: one raise per worker when several are equally
    close; each member's target is the most of its current value and the need, so the command names every member that
    is short and never one already enough. Without a lane, every member of CAPS, and no worker's caps claimed."""
    from .worker_resources import text
    short = lambda own: {key: value for key, value in caps.items() if own.get(key, 0) < value}  # noqa: E731
    fewest = min((len(short(own)) for own in lane), default=None)
    closest = list({(own.get("worker_id"), text(own)): own for own in lane if len(short(own)) == fewest}.values())
    raises = [word_exit("raise", worker_caps(own.get("worker_id", "<worker-id>"), selector, caps=short(own)),
                        ("or " if at else "") + "raise " + ("worker " + own["worker_id"] if "worker_id" in own else "one eligible worker")
                        + "'s short caps (now at " + text(own) + ") with the instance stopped, then ask again")
              for at, own in enumerate(closest)] or [
        word_exit("raise", worker_caps("<worker-id>", selector, caps=caps),
                  "raise one eligible worker's short caps with the instance stopped, then ask again")]
    return [*raises,
            word_exit("lower", lower, "or ask for caps an eligible worker holds") if lower is not None
            else _exit("lower", None, "or ask for caps an eligible worker holds (--cpus/--memory)")]


def no_run_exits(job, selector):
    """0AW (owner 2026-12-25): the exits of a Job with no Run -- schedule its first Run (`templates.schedule_words`), or
    finish it without one (`job finish J --message`: closed satisfied-elsewhere). Words to replace are
    `<placeholder>`s, declared as `fill`."""
    from . import templates
    return [word_exit("schedule", templates.schedule_words(job, selector), "schedule its first Run"),
            word_exit("finish", finish(job, selector, message="<why>"),
                      "or finish it without a Run: it closes satisfied-elsewhere with this message")]


def successor_exits(job, selector, run=None):
    """The exits that redo Job `job`'s work: with `run` (its CURRENT Run) the same-text rerun first, then creating
    the Job that supersedes it and finishing this one naming it. Words to replace are `<placeholder>`s, declared as `fill`."""
    one = word_exit
    exits = []
    if run is not None:
        exits.append(one("rerun", replace_run(job, run, selector, request="<new-uuid>", reason="<reason>"),
                         "rerun the same text, acceptance and source once Run " + run + " has ended"))
    exits.append(one("supersede", create(selector, title="<title>", objective="<objective> (supersedes " + job + ")",
                                         request="<new-uuid>"),
                     "redo it with new text or a newer base: create the new Job, whose objective says it supersedes " + job))
    exits.append(one("finish", finish(job, selector, message=SUPERSEDED),
                     "then finish Job " + job + " (every Run terminal); it closes satisfied-elsewhere with this message, "
                     "which names the new Job"))
    return exits


def successor_refusal(said, job, selector, run=None):
    """A precondition refusal: `said`, the D46 rule, and `successor_exits` as data."""
    return _refusal("refused", "precondition", said + "; " + SUCCESSOR, successor_exits(job, selector, run))
