"""0EC (Drift 0E4: views never hide information): THE one check that a held attempt is classified on every view.

Not a test module: the test modules that drive a held attempt (`test_cancel_retained_proposal`,
`test_job_cancellation_command`, `test_managed_preparation`) call `shown` over their own status read.
"""
from tools import job_observation, job_status


def shown(test, document, run, attempt, member=None):
    """ATTEMPT as the status DOCUMENT's drain safety publishes it (`admission_control.safety.attempts`, with its
    `facts`), SAID for Run RUN in `job status J` (`job_status.run_words`) and in Details (`job_view` facts through
    `owner_facts`, what the TUI's Details and the viewer print), as MEMBER's worker when it is an integration
    member, never on the index row. Answers its published facts."""
    [held] = [one for one in document["admission_control"]["safety"]["attempts"] if one["attempt_id"] == attempt]
    line = (job_observation.HELD_ATTEMPT + attempt + ("" if member is None else " (" + member + " worker)")
            + ": " + job_observation.held_attempt_text(held["facts"]))
    test.assertIn(line, job_status.run_words(document, [run])[run][1])
    [job] = [one for one in document["jobs"] if one["job_id"] == run]
    seen = job_observation.job_view(document, job)
    test.assertIn(line, job_observation.owner_facts([fact for phase in seen["phases"] for fact in phase["facts"]]))
    test.assertNotIn(attempt, job_observation.row_reason(seen))
    return held["facts"]
