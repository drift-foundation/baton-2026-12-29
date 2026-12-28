"""Episode-ending words shared by the Job manager and the dependency-free status readers.

Imports nothing, so `tools.job_observation` can read it without loading the manager package
(08V); `job_manager.documents` re-exports it and keeps the invariants beside its other endings.
"""

CORRECTION_ENDINGS = ("superseded-by-correction",)

# 0H7 (Drift 2026-12-27): an episode whose attempt NEVER STARTED and whose pre-launch custody the owner settled
# (`run settle-attempt`) ends here, and its phase's successor episode opens in the same act on the same checkpoint
# (`episodes.requeue_unstarted`). Nothing ran, so it is no attempt at the work: it spends no round, neither grows nor
# resets a no-progress streak, and is not counted as an admitted attempt.
UNSTARTED_ENDINGS = ("never-started-settled",)
# 0H7: what happens after such a settlement, as the refusals and the status views say it.
UNSTARTED_REQUEUE = ("the manager queues its phase again on the same checkpoint as a new attempt at its next pass "
                     "(no round is spent); a review keeps its line and history")
