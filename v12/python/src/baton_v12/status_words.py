"""Status words, and the command words, shared by the Job manager, the owner commands and the dependency-free status
readers.

Imports nothing, so `tools.job_observation` (the model that shows the word) and the manager package (which names
it in a refusal) read the one spelling.
"""

# 0AM (owner 2026-12-24): an accepted, importable candidate awaiting the owner's integration (formerly READY FOR
# INTEGRATION) -- the one long status word, compact; its detail (the candidate and the command) is the model's.
INTEGRATE = "INTEGRATE"

# 0BY (0AN's rule, owner 2026-12-24): the deferral category under which the Job manager records an owed act that waits
# for the round it replaces to release its worker (`job_manager.episodes.ReleasePending`). It is a hand-over between
# phases, not a refusal needing an act, so the status model shows it as HANDOFF with its recorded sentence.
HANDOVER_DEFERRAL = "handover"


def cancel_run(job, run, selector, *, reason):
    """`job cancel J --run R`: cancel exactly Run `run` of Job `job` (never "the current Run"). The words after the
    installed executable; here (0BB) so the status model names the same command as the manager
    (`baton_v12.job_manager.job_words` re-exports it)."""
    return ["job", "cancel", job, "--run", run, "--instance", selector, "--reason", reason]


def set_resources(job, selector, *, cpus=(), memory=(), run=None, request="<new-request-id>"):
    """0DM: `job set-resources J [--cpus [PHASE=]N]... [--memory [PHASE=]SIZE]... [--run R] --request-id ID`. Here
    (0DF) so the status model names the same command as the manager (`baton_v12.job_manager.job_words` re-exports it)."""
    return ["job", "set-resources", job, *[word for one in cpus or () for word in ("--cpus", one)],
            *[word for one in memory or () for word in ("--memory", one)], *(["--run", run] if run else []),
            "--request-id", request, "--instance", selector]


def replace_run(job, run, selector, *, request, reason, tier=None):
    """`job replace-run J --expect-run R`: a new Run of Job `job` on the same text, acceptance and source. Here (J10)
    so the status model names the same command as the manager (`baton_v12.job_manager.job_words` re-exports it)."""
    return ["job", "replace-run", job, "--instance", selector, "--expect-run", run, "--request-id", request,
            "--reason", reason, *(["--tier", tier] if tier is not None else [])]


def removal_commands(job_id, attempt_id, selector="<instance.json>"):
    """The owner's two supported commands for one attempt's removal (02U): `run settlement-preview`, then
    `run settlement-remove` with the previewed digest. Here (0BB) so the status model names the same commands as the
    settlement owner (`tools.stopped_settlement` re-exports it)."""
    return {"command": ["run", "settlement-preview", job_id, "--instance", selector,
                        "--attempt", attempt_id],
            "then": ["run", "settlement-remove", job_id, "--instance", selector,
                     "--attempt", attempt_id, "--digest", "<digest from settlement-preview>",
                     "--reason", "<why>"]}


# 0BU: the provider failure kind of a provider's content/safety refusal (Codex "This content was flagged for possible
# cybersecurity risk", Claude "... violate our Usage Policy"): the manager classifies it, the status model routes it.
CONTENT_REFUSAL = "content refusal"
# 0BU: the delivery root of an attempt's logs when the status read does not carry the deployment's own
# (`tools.attempt_diagnostics.LOCATOR_OPERAND`): a template word the owner replaces.
LAUNCH_LOGS = "<launch-home>/logs"
# 0BU: where a provider's raw error is read: its whole stdout, as text.
RAW_ERROR = ("read", "--stream", "provider.stdout", "--text")
# 0DF: a Claude turn killed before its terminal record left only its event stream.
RAW_STREAM = ("read", "--stream", "provider.stream", "--text")


def attempt_logs(logs_root, attempt_id, *rest):
    """`attempt logs --logs L --attempt A ...`: one attempt's retained raw output (`tools.attempt_logs_command`). The
    words after the installed executable; the manager's log locators and the status model's raw-error line name it."""
    return ["attempt", "logs", "--logs", logs_root, "--attempt", attempt_id, *rest]


# 0BU: the label naming where a provider failure's raw error is read, before its `attempt_logs` words rendered by
# `command_line.inline` -- in the manager's diagnostic (`model_attribution.diagnostic_of`) and every status view
# (`tools.job_observation`) alike.
RAW_ERROR_LABEL = "raw error: "


def reassign_worker(run, role, worker, expected, *, instance=None, request_id=None):
    """`run reassign-worker R --role ROLE --worker W --expected-worker E`: move a Run role to another eligible worker.
    The words after the installed executable, shared by the scheduler's fix, the worker-lock recovery and the status
    model's content-refusal exit (0BU)."""
    return ["run", "reassign-worker", run, *(["--instance", instance] if instance else []), "--role", role,
            "--worker", worker, "--expected-worker", expected, *(["--request-id", request_id] if request_id else [])]


# 0BB: `job mark-done J --run R`, the words of the one command-table entry (`command_line.filled`), shared by the Job
# archive's steps (`job_manager.job_archive.STEPS`) and the status model's owner choices.
MARK_DONE = ("job", "mark-done", "{job}", "--run", "{run}", "--instance", "{instance}", "--request-id", "{request_id}", "--reason", "{reason}")


# 04O (owner 2026-12-15/16): a Job held by an unmet prerequisite -- the headline, like DECISION and HOST, in place
# of PARKED, QUEUED or a nominated Run's prerequisite BLOCKED. DECISION and failure states win over it. Its one detail
# line is `prerequisite_line`; removed edges, history and the met/unmet reasoning stay in `job prerequisites J`.
DEPS = "DEPS"


def job_named(display_id, work_id):
    """0B2: how a Job is named to the team: its display id; one that has none says so (never the raw Work id as if it
    were its name). `work_dependencies.shown_id` (from Authority) and `prerequisite_line` (from a snapshot) spell it."""
    return display_id or "Job " + work_id[-8:] + " (no display id)"


def _live_edges(work):
    """04O: the published Job's current (unremoved) prerequisite edges, Authority's `prerequisites` graph member."""
    graph = work.get("prerequisites") if isinstance(work, dict) else None
    edges = graph.get("edges") if isinstance(graph, dict) else None
    return [one for one in edges or () if isinstance(one, dict) and not one.get("removal") and isinstance(one.get("requires"), str)]


# 04O review r1 (10): the evaluation's reason for a satisfying Run whose DONE receipt cannot be read
# (`work_dependencies._evaluated`) -- unknown evidence, never open.
RECEIPT_UNAVAILABLE = "satisfying Run receipt unavailable"


# 04O round 4 (owner-approved shape): THE classification of a Job's prerequisites (`prerequisites_of`), one of these.
# ABSENT: no current edge -- every view reads exactly as before 04O. HELD: a current edge not DONE. UNKNOWN: none held,
# but one whose evidence is unreadable (never met). SATISFIED: every current edge DONE.
ABSENT, HELD, UNKNOWN, SATISFIED = "absent", "held", "unknown", "satisfied"
# The classes a Job shows DEPS for, in place of its other waiting words.
DEPS_CLASSES = (HELD, UNKNOWN)


def prerequisites_of(work):
    """04O: THE ONE classification of published Job WORK's prerequisites, every view's (index, phase pane, Details,
    pending creations): {"state": ABSENT | HELD | UNKNOWN | SATISFIED, "edges": [{"work_id", "display_id", "state",
    "word"}]}, each current edge classified HELD, SATISFIED or UNKNOWN with the one word its Details line shows (open,
    closed, done, unknown). Read from the published evaluation (`dependency_view`, `work_dependencies.evaluate`) only,
    never from what a view's filter shows: SATISFIED only with a DONE receipt (a non-empty mapping) for that edge in an
    evaluation whose `ready` is a boolean; UNKNOWN for no evaluation or entry, an unreadable one (no `done`, or one
    that is no receipt), an unavailable receipt, or an evaluation that contradicts its entries (not ready, all DONE);
    otherwise HELD, `closed` when the evaluation says that prerequisite's Job is closed, else `open`."""
    evaluated = work.get("dependency_view") if isinstance(work, dict) else None
    readable = isinstance(evaluated, dict) and type(evaluated.get("ready")) is bool
    known = {one.get("work_id"): one for one in (evaluated.get("prerequisites") or () if readable else ()) if isinstance(one, dict)}
    edges = []
    for edge in _live_edges(work):
        one = known.get(edge["requires"])
        done = (one or {}).get("done", False)
        if one is None or one.get("reason") == RECEIPT_UNAVAILABLE or done is not None and not (isinstance(done, dict) and done):
            state, word = UNKNOWN, "unknown"
        elif done is not None:
            state, word = SATISFIED, "done"
        else:
            state, word = HELD, "closed" if one.get("status") == "closed" else "open"
        edges.append(dict(work_id=edge["requires"], display_id=(one or {}).get("display_id"), state=state, word=word))
    if readable and evaluated["ready"] is False and edges and all(one["state"] == SATISFIED for one in edges):
        edges = [dict(one, state=UNKNOWN, word="unknown") for one in edges]
    states = {one["state"] for one in edges}
    state = ABSENT if not edges else HELD if HELD in states else UNKNOWN if UNKNOWN in states else SATISFIED
    return dict(state=state, edges=edges)


def needs_text(works, work):
    """04O: what the one classification (`prerequisites_of`) names for published Job WORK's current edges, by display
    id -- "04E (open), 035 (done)" -- or "" with none. WORKS is the snapshot's {work_id: Job} (may be empty): a
    prerequisite it lacks keeps its evaluation's display id. The Details line and a held phase both say it."""
    def shown(one):
        return job_named((works.get(one["work_id"]) or {}).get("display_id") or one["display_id"], one["work_id"])
    return ", ".join(shown(one) + " (" + one["word"] + ")" for one in prerequisites_of(work)["edges"])


def prerequisite_line(works, work):
    """04O: the Job's ONE prerequisite line, from the published snapshot only -- "Needs: 04E (open), 035 (done) ·
    Needed by: 05C" -- or None when it has no current edge either way. WORKS is the snapshot's {work_id: Job}; a
    prerequisite it lacks (archived, filtered out) keeps its evaluation's display id."""
    needs = needs_text(works, work)
    needed = [job_named(other.get("display_id"), other_id) for other_id, other in works.items()
              if isinstance(other_id, str) and any(edge["requires"] == work.get("work_id") for edge in _live_edges(other))]
    parts = (["Needs: " + needs] if needs else []) + (["Needed by: " + ", ".join(needed)] if needed else [])
    return " · ".join(parts) or None


def ids_words(ids):
    """0D5: THE ONE wording of the ids a reason names, whole ("declared base <commit>, candidate <hex>"), each a
    [label, id] pair; Details and `job status` print them, index rows never do."""
    return ", ".join(str(label) + " " + str(value) for label, value in ids or ())
