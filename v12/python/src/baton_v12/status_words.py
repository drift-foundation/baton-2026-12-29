"""Status words, and the command words, shared by the Job manager, the owner commands and the dependency-free status
readers.

Imports nothing, so `tools.job_observation` (the model that shows the word) and the manager package (which names
it in a refusal) read the one spelling.
"""

# 0AM (owner 2026-12-24): an accepted, importable candidate awaiting the owner's integration (formerly READY FOR
# INTEGRATION) -- the one long status word, compact; its detail (the candidate and the command) is the model's.
INTEGRATE = "INTEGRATE"


def cancel_run(job, run, selector, *, reason):
    """`job cancel J --run R`: cancel exactly Run `run` of Job `job` (never "the current Run"). The words after the
    installed executable; here (0BB) so the status model names the same command as the manager
    (`baton_v12.job_manager.job_words` re-exports it)."""
    return ["job", "cancel", job, "--run", run, "--instance", selector, "--reason", reason]


def removal_commands(job_id, attempt_id, selector="<instance.json>"):
    """The owner's two supported commands for one attempt's removal (02U): `run settlement-preview`, then
    `run settlement-remove` with the previewed digest. Here (0BB) so the status model names the same commands as the
    settlement owner (`tools.stopped_settlement` re-exports it)."""
    return {"command": ["run", "settlement-preview", job_id, "--instance", selector,
                        "--attempt", attempt_id],
            "then": ["run", "settlement-remove", job_id, "--instance", selector,
                     "--attempt", attempt_id, "--digest", "<digest from settlement-preview>",
                     "--reason", "<why>"]}


# 0BB: `job mark-done J --run R`, the words of the one command-table entry (`command_line.filled`), shared by the Job
# archive's steps (`job_manager.job_archive.STEPS`) and the status model's owner choices.
MARK_DONE = ("job", "mark-done", "{job}", "--run", "{run}", "--instance", "{instance}", "--request-id", "{request_id}", "--reason", "{reason}")
