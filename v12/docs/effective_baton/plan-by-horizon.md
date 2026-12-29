# Plan by horizon: upcoming release, next release, later

This is the standard way to plan with Baton, for every team. A **horizon** is the label saying when a Job should land. Give every open Job exactly one, so anyone can see at a glance what lands soon, what is coming, and what is only remembered. Its value is yours: a version (`14.14`, `0.41`), a date or sprint, or plain words (`soon`, `next-week`); `later` means no ETA. With release numbering, three horizons are enough:

- **Short term: the upcoming release's label.** Hot items, bugs and showstoppers: what the next release must not ship without. Add `hot` beside it for a big bug.
- **Mid term: the next release's label.** Pressing matters you intend to do soon, but not at any cost: they never hold up the upcoming release.
- **Long term: `later`.** Kept so it is not forgotten; no ETA. A Job here is not thrown away, but nobody plans it yet.

Label a Job when you capture it, and move it when its horizon changes: add the new horizon's label and remove the old one, so it always carries exactly one. Each command takes its own fresh request ID (a UUID):

```sh
baton-v12-stack job create --instance I --request-id K1 --label <upcoming-release> --title '...' --objective '...'
baton-v12-stack job label J --instance I --request-id K2 --label <next-release>
baton-v12-stack job unlabel J --instance I --request-id K3 --label <upcoming-release>
```

`baton-v12-stack job list --instance I --label <release>` lists one horizon.

`hot` extends to prerequisites: whoever adds `hot` to a Job, or adds a prerequisite edge to a `hot` Job, labels every open prerequisite `hot` too, directly or through a chain, so the important Job is not held by work nobody treats as important.

When a release is cut, its label's leftover open Jobs are sorted again: the ones that are still short term move to the new upcoming release, pressing ones to the release after it, and the rest to `later`. Keep the upcoming release small; a Job that needs a design ruling, or keeps bouncing between implementation and review, waits a horizon further out until it is ready.

The other standard labels (the work type `bug`, `feat` or `rsrch`, bugs first within a release; `hot`, `decision`, `accepted`, `merged`) are in [Effective Baton](../EFFECTIVE-BATON.md#standard-labels).
