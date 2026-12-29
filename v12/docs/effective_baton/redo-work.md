# Redo work in a new Job

Suppose Job J's Run was cancelled or failed, and the next attempt needs new acceptance, a new scope or a newer source commit. (A new title or objective alone is `job revise` then `job replace-run`, below.) Create a new Job whose objective says `supersedes J`, then finish J naming it. This is the supported path, not a workaround:

```sh
baton-v12-stack job create --instance I --request-id K --title 'Search filter, second try' \
  --objective 'Next and previous match visit only visible rows (supersedes J). Brief: docs/briefs/search-filter.txt.'
baton-v12-stack job finish J --instance I --message 'Superseded by J2'
```

`J2` is the Job ID the create receipt names. Then schedule J2 with `job schedule` as usual.

With a message and no delivering commit, `job finish` closes J satisfied-elsewhere: status shows it SATISFIED with your message as the reason, even though J itself delivered nothing. The message naming J2 is what says where the work went, so name it.

The other commands do not do this:

- `job replace-run J --expect-run R` reruns the same text, acceptance and source in a new Run of J. It refuses new text, acceptance, scope or source, naming these commands.
- `job schedule` starts only a Job that has never had a Run. A cancelled Job shows PARKED, but it had a Run, so `job schedule` refuses it, naming these commands.
- `job revise J` records a new title or objective while J is parked with no Run, or once J's current Run has ended (cancelled, failed or refused); it refuses while that Run is live, and a Job whose Run was DONE is redone as a new Job. After an ended Run, `job revise J` then `job replace-run J --expect-run R` runs the new text in J's next Run; the ended Run keeps the text it ran.

```sh
baton-v12-stack job revise J --instance I --request-id K --objective 'Next and previous match visit only visible rows.'
baton-v12-stack job replace-run J --instance I --expect-run R --request-id K2 --reason 'Run the revised objective'
```

What each path can change:

| Path | Text (title, objective) | Acceptance | Scope | Source |
| --- | --- | --- | --- | --- |
| `job replace-run` alone | no | no | no | no |
| `job revise`, then `job replace-run` | yes | no | no | no |
| a new Job that supersedes J | yes | yes | yes | yes |

`job finish` needs every Run of J to be terminal. A Run at INTEGRATE or held by you is completed first with `job complete-run J --run R --message <text>`; `job finish` names that command for each such Run.
