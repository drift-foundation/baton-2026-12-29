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
