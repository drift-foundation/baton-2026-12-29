# Take over after an agent stops

Open the Job detail and identify the phase, attempt, and runtime:

```sh
baton-v12-stack job status J --instance I
```

An observed container exit tells you that attempt stopped executing. Check separately whether Baton retained a candidate, recorded verification, and released the writer grant. A commit may be recoverable even if the worker exited before it delivered a valid response.

To pause automatic advancement, take manual control with the Job ID and a fresh UUID as `--request-id K` (the same K replays the receipt):

```sh
baton-v12-stack job take-manual-control J --instance I --request-id K
```

It pins the Job's current Run; add `--run R` to act on another Run of the Job (required when the Job has more than one candidate Run). Read the receipt for the control mode and in-flight attempts. Takeover can succeed while writer cleanup is outstanding. Keep the checkout and custody bundle until the exact grant is settled and the retained candidate has been verified. If the manager refuses a recovery action, use its recorded reason to decide what to repair.

## Continue by hand, offline

With the Job under manual control, write the Run's latest retained work -- accepted or not, including what a worker kept but never published -- as a working copy you can edit and commit with no worker and no network:

```sh
baton-v12-stack job candidate J --instance I --run R --latest --checkout DIR --request-id K
```

`--diff FILE` writes the same change as one patch instead. `--run R` names the Run you took over (default: the Job's current Run). The command changes no Job or Run and never overwrites an existing `DIR` or `FILE`; it keeps a receipt of request K in the instance, so the same K answers the same again and leaves your edits alone; a new id is simply a new export. It prints the base, head, label (accepted, not accepted, or never published) and the diff's sha256. In `DIR`, `git diff baton-base` is the whole change so far. It also prints the next commands in working order: create your own Job naming J in J's project and open its host Run (no worker needed); once your change is committed on main, `job finish <new-job> --commit <commit> --repository <repository>`; then complete the held Run and finish J naming your Job (`job finish J --message 'Superseded by <new-job>'`).
