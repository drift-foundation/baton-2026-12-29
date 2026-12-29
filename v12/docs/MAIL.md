# Cross-team mail

Teams whose instances run on one host send each other messages. Each message is a file in the receiving team's
mailbox and a post on the Job it is about.

This release covers the format, the mailbox, the registry, `mail setup`, sending (slice M1), receiving (slice M2)
delivery to workers (slice M3, "Delivery to workers") and the display (slice M4, "Seeing the mail"). See "What comes
later".

## Setting up

```
baton-v12-stack mail setup --instance <instance.json>
```

Its optional operands are `--team T`, `--project P`, `--mailbox DIR` and `--registry DIR`.

- **The team.** It is the team name the instance was installed with (`instance bootstrap --team`). Only an
  instance installed without one names it with `--team`.
- **The project.** New conversation Jobs belong to it. It is the only registered project unless `--project` names
  one.
- **The mailbox.** It defaults to `<config root>/mail/mailboxes/<team>/`, outside the instance, so it survives
  export, load and a move. The config root is `$XDG_CONFIG_HOME/baton`, else `~/.config/baton`.
- **The registry** is shared by every team on the host. It defaults to `<config root>/mail/registry/`.

What `mail setup` does:

1. It makes the mailbox and its directories, each mode 0700.
2. It writes `<instance>/config/mail.json`, the instance's one mail configuration. There is no environment
   override.
3. It writes the team's registry entry, `<registry>/<team>.json`.

Running it again with the same values changes nothing. It refuses, naming the setup that works, when:

- the instance already has another team or mailbox;
- the registry already gives the team another mailbox (one team has one mailbox).

**Registration.** Each time the instance's manager starts serving, it rewrites the team's registry entry with a
fresh `seen_at`, whether or not the team has any Job or mail, when the entry names this instance. It never writes a
missing entry or one naming another instance: that is `mail setup`'s explicit act. A failure never stops the manager. It is reported once
on the manager's log, with the `mail setup` command that repairs it.

## Sending

```
baton-v12-stack mail send --instance <instance.json> --to <team> --subject <subject> --body-file <file> --request-id <new-uuid>
```

- **The body.** It comes from `--body-file F`, from `--body TEXT`, or from standard input with `--body -`.
- **Optional operands.** `--job J`, `--reply-to MSG` (repeatable), `--thread T`, `--regarding TEAM/JOB`
  (repeatable), `--closes` and `--reply-required`.

**The kind (owner, 2026-12-25).** Every message is one of two kinds, chosen by the sender:
- **FYI**, the default: an announcement or a shared tip. It asks nothing. The receiver sees it as new until it is
  read, then as nothing; the sender never waits on it.
- **REPLY NEEDED**, with `--reply-required`: the other team owes an answer. Until a reply of theirs answers it
  (`mail send --reply-to MSG`), it is an act due on their side, read or not, and it waits on ours. A closed thread
  owes nothing.

A closing message asks nothing, so `--closes` with `--reply-required` is refused, offering each of the two sends.
A team whose instance does not register the kind (an older release; its registry entry's `reads` lacks
`baton.mail/1+reply_required`) is sent FYI only: a reply-required send to it is refused with the FYI send as its exit.
Its serving manager registers the kind by itself once it runs this release. `mail send` says the kind it sent.

**The conversation Job.**
- `--job J` posts the message in J's `mail-<thread>` thread, and replies come back there:
  - `--reply-to MSG` (at most 16, all in one thread) answers messages of J's mail threads and continues their
    thread;
  - `--thread T` continues thread T without answering anything;
  - with neither, the message starts a new thread on J (plan 2.2).
- Without `--job`, the send captures a new parked Job titled with the subject. It is labelled `mail` and `later`,
  and its objective is the rendered message.
- A closed Job never takes mail. Start a new conversation instead; the refusal prints the command. The Job is
  checked again inside the recording transaction, so a send interrupted before its post never posts after the close.
- Only the instance its team name names may use the team's mail. A retired instance, or one its team name does not
  name yet, is refused naming the live one, before `mail setup` or `mail send` writes anything.

**The steps, in this order.**
1. **Checks.** The receiving team must be registered, must read `baton.mail/1`, and its `new/` must be a private
   directory. This team's own mailbox must be one too. The body must be at most 14 800 bytes, counted before it is
   decoded. Every refusal here sends and records nothing.
2. **Bind.** The request id is bound to the command's complete arguments, with the time, thread and replies it
   composed, and, without `--job`, the project the new Job is captured in. This is the request record (05Q), not
   the message. A failure after this step says the request is bound, and whether the message is already recorded
   (read from the Job's posts, so a retry of a recorded message never says "nothing was recorded").
3. **Persist.** The message is written to this team's `outgoing/<message-id>.json` before the post and the
   publication.
4. **Record.** The message is recorded as an `out` post on the conversation Job, in one Authority transaction that
   captures the Job when there is no `--job` and opens the thread.
5. **Publish.** The message is published into the receiving team's `new/` once. An existing file there is never
   replaced: an earlier run already published it.
6. **Move.** This team's copy moves to `sent/`.

**Rerunning.** A rerun under the same request id publishes the same bytes:
- the bytes are always composed again from the bound request, with its original time, thread, replies and project;
- stopped after step 5, the publication is found, and only the move remains.

The same request id with any other operand (an omitted `--reply-to` included) is refused, naming the operand that
differs.

**Across a move (M2).** The whole-instance move (`instance export`, `instance import`) carries the request record, so
a rerun there replays. A request whose record is missing (a move by the retired Jobs-only `job export`/`job load` of
an earlier release carried none) is still matched by its message:
- **the kept envelope is the message's identity.** Before binding anything, the rerun is compared with this team's
  copy in `outgoing/` or `sent/`: its Job, thread, replies, receiver, subject, body, `regarding` and `--closes`,
  each resolved as a fresh send resolves it (`--job` omitted means "the Job this request captures"; a default thread
  is derived from the request id). Any difference is refused naming the original values, with the original command
  to repeat, and nothing is bound or captured. The exact rerun reuses the kept time, thread, replies and Job id, so
  it composes the same bytes;
- a message already recorded is found by its post's record on the loaded Job and is never recorded twice; only the
  publication and the move remain.

A copy that was never recorded before the move is recorded once on the new instance. Without `--job` its new Job is
captured there, and the envelope keeps the Job id the first run named; the command reports the Job that holds the
post.

**Publication not confirmed.** When publishing or moving fails after step 3, the message is recorded and kept in
`outgoing/`. `mail list` and `mail show` call it "publication not confirmed", never "unpublished": the receiver may
already hold it. The refusal prints the same command to rerun.

**Size.** A body over 14 800 bytes is refused with the fix: send several messages in the same thread. Each later
part names the conversation with `--job` and `--thread`. Citing a file in your repository is no substitute, because
the receiving team cannot read your source.

### Broadcast: `--to-all` (Job 089, owner 2026-12-20, 2026-12-25, 2026-12-27)

```
baton-v12-stack mail send --instance <instance.json> --to-all --subject <subject> --body-file <file> --request-id <new-uuid>
```

One command sends the same message to every other team in the shared registry, for an instance-wide notice such as
a policy change. Any team may send one. `--to-all` replaces `--to`; it starts a new conversation, so `--job`,
`--thread`, `--reply-to` and `--closes` are refused with it. The body limit, `--regarding` and the kind (FYI by
default, `--reply-required` to ask each team for an answer) are as for one message.

- **Built on team mail.** Each receiving team gets its own message, an ordinary `baton.mail/1` envelope in a thread
  of its own; nothing in the format names a broadcast. Each team receives it on one conversation Job of its own and
  reads and answers it there. No thread is ever shared between teams.
- **One Job on the sender's side.** The broadcast captures ONE parked Job titled with the subject (labelled `mail`
  and `later`; its objective says it went to every registered team). It holds one thread per receiving team, and
  each team's replies come back to its own thread there, counted on that Job.
- **The broadcast record.** Before anything is bound, this team keeps one record of the broadcast
  (`baton.mail-broadcast/1`, `<mailbox>/broadcasts/<broadcast-id>.json`, written once and never replaced): the
  request id, the time, the conversation Job, the subject, the body's SHA-256, `regarding`, the kind and the roster,
  every other team the registry named then, each with its copy's message and thread id (derived from the request id
  and the team). A registry that cannot be listed refuses; one that names no other team refuses; so does one that
  names more other teams than one record can (512, the canonical document bound; a host has a handful of teams),
  naming the count and the bound, with `mail send --to TEAM` for each team as the exit. Nothing is sent.
- **The steps.** The request id is bound in the transaction that captures the Job. Then each team's copy goes
  through the steps of one message above (check, persist, record, publish, move), by the same code.
- **A team not delivered.** A team whose registry entry or mailbox refuses, or whose publication is not confirmed, is
  named with the reason. Every other team is still delivered. The command then exits refused with one exit per such
  team: the same command, under the same request id, to rerun once that is repaired. When the broadcast's Job was
  closed meanwhile, nothing more is recorded on it: that team's exit sends it the message alone, as a new
  conversation.
- **Rerunning.** The same request id sends nothing new to a team already delivered and prints the same receipt
  (each delivered copy, then the totals). It delivers only to the teams of the record, never to a team registered
  since. The record and the copies travel with a move, the binding does not: the exact rerun on the new instance
  finds the record and its Job (the instance move keeps the Job's id, so it is found even when no copy was recorded on it)
  and replays the same way. A request bound here whose record is missing (a mailbox restored without it) sends
  nothing more: whom it went to is not composed again from today's registry; the exits are `mail list` and a
  fresh-id send. Any other operands under that request id
  are refused, with a fresh-id send as the exit.

## Reading what was sent

- `mail list --instance I` lists the registered teams (each AWAY one with its notice, and each with when it last read
  its mail; "AWAY and receipts"), then every message in `outgoing/`
  ("publication not confirmed") and `sent/` ("sent", with its receipt: "received" or "not received yet"; "AWAY and
  receipts").
- `mail show MSG --instance I` prints one of those messages as JSON: its state, its file and the envelope.
- Each broadcast is listed from its record under `Broadcasts sent:`: its id, subject, Job, time, kind and team count,
  then each team of its roster with its copy's message id and state: "sent", "publication not confirmed" or "not
  delivered" (nothing was persisted for it yet). `mail show` of a copy adds `broadcast`, the record with each team's
  state.

The conversation itself is the Job's thread, read with `job discussion` or `job status`.

## Receiving

```
baton-v12-stack mail receive --instance <instance.json>
```

The serving manager receives by itself: at the end of each wait interval it checks the mailbox, and between two
sweeps it records every message waiting in `new/`. `mail receive` does the same by hand, for example with the stack
stopped. One lock, `<mailbox>/.lock`, keeps the two from reading `new/` at once; the manager skips a round while the
command holds it. **Ownership is positive:** only the instance the team's registry entry names receives, sends or
registers, and it checks that before reading the mailbox. A missing entry is no ownership; neither is an entry
naming another instance (another installation ran `mail setup` for the team), nor a team name naming another
installation (retired, or not named by it yet). Only `mail setup` (an explicit act) writes the entry, never a
manager's registration. A refusal names the owner and `mail setup --instance I --team T --project P`.

**Where a message goes.** A thread has at most one open holder, and each message goes to exactly one Job:
1. **The thread is held by an open Job:** that Job. This includes the replies to a message this team sent: the send
   opened the thread on its conversation Job (`--job J`, or the Job it captured). It holds after a `closes`
   message too: the thread reopens.
2. **The thread is held only by closed Jobs:** a closed Job never takes mail. A new parked Job titled with the
   subject continues the conversation. It is labelled `mail` and `later`, its objective names the closed Job, and
   every earlier message of the thread is copied onto it with its original author and time, with this team's read
   marks, so what was read stays read. Later messages go to
   it (rule 1).
3. **A new thread whose `regarding` names exactly one open local Job:** that Job (the thread is opened on it).
   Closed Jobs it names are not counted.
4. **Otherwise:** a new parked Job titled with the subject, labelled `mail` and `later`. Its objective is the
   rendered first message.

Messages are recorded in the order their senders wrote them (`created_at`, then publication time). `mail receive` follows each message it received (recorded
now or already) with its head, indented, whose first line is its kind (`REPLY NEEDED` or `FYI`).

**One Job and one post.** Each message is recorded in one Authority transaction: the capture when one is needed,
the copied history, the thread and the `in` post. Its file then moves to `done/`.
- Whether a message is already recorded is read from the posts themselves (the thread name and line 1), before
  anything else. A message stopped after its transaction, or recorded on a Job that was exported and loaded here,
  only moves to `done/`.
- A message stopped before its transaction left nothing and is recorded on the next run.

**Bad messages** move to `bad/` with `<id>.reason`, and nothing is recorded:
- a file that is not a valid `baton.mail/1` envelope;
- an envelope whose `message_id` is not its file name, or that is addressed to another team;
- a second copy of a message id already received that is not the same message. A message's identity is its id,
  whatever its thread: `done/<id>.json` is looked up first, then the post by its thread. The first envelope and its
  post are kept, and the reason names the members that differ.

**Left in `new/`.** A message the Authority refuses for a reason of this instance (for example, the configured
project cannot take the new Job it needs) stays in `new/`; messages for existing Jobs are still recorded. `mail receive` lists it with the reason, says the rest was recorded,
and prints itself to rerun once that is repaired. The manager says it once per round on its log.

**The manager's other mail chores.**
- A copy left in `outgoing/` by a finished send whose `out` post is recorded is published and moved to `sent/`,
  so "publication not confirmed" settles within one interval. A copy younger than 60 seconds belongs to a running
  send. A copy never recorded is left to its own `mail send` rerun.
- The registry entry is rewritten, seen now, once it is an hour old.

**Turn state** is derived from a thread's records (`mail.turn`). The replies we owe are the incoming reply-required
messages no later outgoing message answers (`in_reply_to`), read or not. The messages for us are the incoming ones
we have not read (no reply of ours answers them and none is marked read, "What each side sees") and every reply we
owe. The ones waiting are our reply-required messages not answered; an FYI never waits. The thread is closed when its
last message closes it. Closing a thread clears what is owed and what waits, whichever side closed it, but a message
for us stays for us until read, a closing one included. A later message reopens the thread and what is owed and
waiting counts again. M4 shows it ("Seeing the mail").

## Seeing the mail

A copilot keeps one watch running (`utils/baton-watch`, shipped beside the release, which wakes while any Job holds
mail for us) and answers on the Job a message arrived on: [Stay in the loop](effective_baton/stay-in-the-loop.md).

Every Job's mail is counted from its records by one function (`mail.counts`): **total** is every mail post of its
`mail-*` threads, in and out; **new** is the messages for us (incoming and not read yet: no reply of ours answers
them and they are not marked read, whether or not the thread is closed; and every reply we owe). The status
snapshot copies only the record and the header of each mail post (up to the blank line before the body), so the
count costs no message bodies; each Job with mail carries `mail = {total, new, waiting}`, and `owed` when we owe
replies: one `{message_id, team, subject, created_at, number}` each, `number` its place among the Job's mail
messages (1 = the first, as `total` counts them). A closed Job's thread continues on a new Job holding a copy of its history, so
a closed Job keeps its total and counts nothing new or waiting: each message is counted once. Every view (status,
the TUI list and Messages tab, `mail show --job`) reads this one rule (`mail.owes`).

- **A reply owed is an act due** (owner, 2026-12-25), like an owner decision, and more intrusive than new mail. Each
  is one line, `reply owed to <team>: <subject> (mail #n, since <time>)` (`mail.owed_line`; `n` the message's mail
  number, `mail.numbers`: its place among the Job's mail messages, owner posts not counted): `status` prints it among
  the Job's attention lines, the TUI as the Job row's sub-row (`↳ `), the Job's information in Details, and
  `job decisions J` lists it (`replies_owed`, and in `due`; where nothing else is due, `owner_action` is
  `owner-decision`) with the exact reply as a structured exit
  (`reply_exits`: `mail send --instance I --to TEAM --subject <subject> --body-file <file> --job J --reply-to MSG
  --request-id <new-uuid>`). Reading never clears it; only our reply on that message, or the thread closing.
- **TUI Jobs list.** A `MAIL` column `total/new`, e.g. `3/1`, in the cells the team and project gave back, and
  `3/1 REPLY` while the Job owes a reply, in the capitals of an attention word like BLOCKED, steady. It is blank for
  a Job without mail; a change of the cell blinks once (0BL), nothing blinks while it stays. An unread FYI counts only
  in `new`. The header says
  `· N for us` (the new messages of every Job) and `· N waiting intake`, or `mail unknown` when the mail could not
  be read. Key `f` lists only the Jobs with new mail, whatever the label filter;
  `f` again returns to the label filter's list.
- **TUI Details.** The Messages tab tells the whole conversation, `2 Messages T/N` showing the Job's published MAIL total/new (the TUI counts no mail of its own). Each
  mail message names its message id (what `mail send --reply-to` takes), its thread and its mark (`REPLY mail #n`, a
  reply we owe, steady capitals, `n` the number status names; `new`, not read yet, `new · fyi` for an FYI; `waiting
  for TEAM`; `fyi`, a read FYI or ours; for a reply-required one `answered`, `read` (read, not answered) or `not
  answered` (its thread closed first); none on a closed Job; `closes the thread`, `reopens the thread`) and each attempt it reached: `delivered to N` (at launch), `published to N` (into its exchange
  during its turn; its phase-start page is not its turn), `handled by N` (its catch-up report). A received message the Run never handled says `not handled
  by this Run (holds INTEGRATE)`. A Job without a Run says `Mail: 3 messages, 1 new for us` in its information.
- **`mail show --job J`.** The Job's whole mail conversation as JSON, thread by thread: the thread, the other team,
  `for_us`, `owed`, `waiting`, `read`, `closed`, `reopened_by` and every message whole with its `kind`, its record
  and its head, whose first line is its kind (`REPLY NEEDED` or `FYI`), as they stood when shown.
  It reads them: each incoming message it shows that was new is then marked read.
- **`status`.** One line by the counts, when there is mail or a mailbox is set up:

      mail       team ours; 2 for us in 1 Job; 1 reply owed; 1 waiting for other teams; 1 waiting intake

  (`N replies owed` only when there are any.)

  It adds `bad` and `publication not confirmed` mailbox entries and the Runs held by mail they never handled, when
  there are any. The instance member `mail` = `{team, waiting_intake, bad, unconfirmed, for_us, jobs, waiting,
  held_unhandled}` is composed once, by the shared status read, over every Job before any filter; `status`,
  `status --json`, the publisher behind the TUI and a replayed snapshot (`--snapshot`) all read that one member, and
  no filter changes it. A mailbox change alone (a new intake) makes the publisher read again, like a store write.
  The mailbox is read only while this instance owns its team's mail. When the mailbox or the Jobs cannot be read the
  member is `{team?, unavailable}` with the reason and no count at all. Each Job with mail has a `Mail:` line.
  The member carries `owed`, the replies owed, only when there are any. `status --until-change` wakes on a new
  reply-required message as on any new mail (it raises `new`).
  `baton status --for-us` (and the TUI's `f`) lists only the Jobs with new mail; when the mail cannot be read it says
  the mail is unknown, never that there is none. With none, it says `No Jobs with new mail for us`.

### AWAY and receipts (Job 0G9, owner 2026-12-27)

Found 2026-12-27: a team's manager was not running while its publisher was. A reply sat in its `new/` for hours, the
sender's `mail show` said `sent`, and the receiver's `status --for-us` said nothing new, so its copilot waited
forever. Now nobody waits on a team that cannot receive.

- **AWAY.** A team is AWAY while its instance's manager is not running (it receives; its process record is absent or
  names no live process), or while it set an AWAY notice (Job 0F8, owner 2026-12-27; set it before going down):

      baton mail away --instance I --message "Moving to a new box. Ask team web meanwhile." --until 2026-12-29T08:00Z
      baton mail away --instance I --clear

  The message is free text (several lines allowed, at most 4096 bytes), whatever the team wants senders to find (who
  to ask instead, when it is back, what is running, links), shown verbatim; there are no fixed fields. `--until` is
  optional, an absolute time with its zone (a time without one is refused, never read as local). The notice is one
  document, `away.json` in the root of the team's mailbox (`baton.mail-away/1`: `message`, `set_at`, `set_by` (the
  team), optional `until`), which every sender reads from the mailbox the team's registry entry names, never through
  its instance, so a copy moved aside or imported elsewhere changes nothing. Another version, or a time that names no
  real moment, is refused by every reader and said (`its AWAY notice is unreadable`), never read as no notice. Mail
  still arrives while away and is received as ever. One classification (`mail_command.away_causes`) serves both sides
  and keeps both causes when both hold: a team AWAY by notice whose manager also stopped still says its manager is not
  running, and a wait still ends at once. A `mail away` whose write is not confirmed names the same command again
  (each value by the one option rule; a message of several lines as a fill).
- **Last read (presence, no action needed).** Each time a team reads its mail -- the serving manager's intake, `mail
  receive`, `mail show --job J`, `mail show MSG` (once its output is written) -- it is recorded read now in
  `last-read` in the root of its mailbox (`baton.mail-last-read/1`: `schema`, `last_read`; a name no registry listing
  takes as an entry), and its registry entry is rewritten seen now. Never in the registry entry (Job 0K3): every
  release on a host reads the shared registry, and an earlier one refuses any member it does not know, so the
  entry keeps exactly its six members; an entry an earlier release wrote with a `last_read` member is still read (that time
  shown until the team's own record exists) and is rewritten with the six at the team's next registry write. Only the
  instance that owns the team's mail writes it, a refused command writes nothing, and an entry this build cannot read
  is left as it is (said on standard error). `mail send` (each
  broadcast copy too) prints `team T last read <time> (N ago)` after any AWAY notice, and `mail list` shows it for
  every team: `last read never` for a team that never read its mail. Every time is absolute UTC (`set_at`, `until`,
  `last_read`); its age is computed where it is shown (`away since <time> (N ago), until <time> (in N)`), so a copy on
  another box still says when. Status keeps the times alone (no age), so its member is stable between reads.
- **Moves.** `instance export` carries the notice and the registry entry from the shared mail root beside the
  instance (`beside/mail-away.json`, `beside/mail-registry.json`; `check-dump` validates each with its reader);
  `instance import` writes each only where this host has none, and a registry entry it wrote that way is the dump's
  own: it then names the imported instance. A host that has them keeps its own (the round trip compares them). The
  last read is never carried (owner 2026-12-29): after a move it shows again at the team's next read. Export carries
  an entry holding a `last_read` member with the six members; one a dump carries so is written with the six members,
  and the round trip compares it so, written or this host's own.
- **The receiver's own view.** Its `status` (and `--for-us`) prints under the `mail` line
  `this team is AWAY: this instance's manager is not running, so no message waiting in its mailbox is received; other
  teams see this team AWAY; 1 message waiting in its mailbox`, then the exits: start the instance (its lifecycle
  `start`), or `mail receive --instance I` by hand. An AWAY notice offers `mail away --clear`. `status --json`
  carries it as the member `mail.away = {states, why, exits}` (`states` holding `manager-stopped` and/or `declared`).
  The TUI header says `AWAY: not receiving` (or `AWAY`). The Jobs list gives the attention at most one line, bounded
  like the temp-space notices (the first line, the count and `:workers`; a marker on a head line when no row is
  left), so the Jobs stay; `:workers` prints every line and the exits whole first, and scrolls
  (`work_views.away_lines`, what status prints). Declaring away while the manager is stopped says nothing is
  received until it starts; a rerun of a send to an AWAY team names the message's receipt. `status --until-change` whose first reading finds this instance's manager not
  running ends at once with `mail: this team is AWAY: ...` (exit 0) instead of waiting for mail that cannot come.
- **Receipt.** `sent` says the message was published into the other team's `new/`. The sender then reads, by the
  file name alone, where the receiver's mailbox holds it: `done/` is `received` and `bad/` `refused by the receiver as
  bad` (both first: a send's recovery may publish again what the receiver already took), else `new/` is `not received
  yet`. `mail list` prints `sent, received` or `sent, not received yet` (naming the team's
  AWAY when it is), each broadcast copy too; `mail show` adds `receipt`.
- **The sender's view.** `mail send` says `team T is AWAY: ...; the message waits in its mailbox until it is
  received` (the message is delivered all the same), then `team T last read ...`; `mail list` marks each AWAY
  registered team with its notice and says when each last read its mail. The sender's status names each reply-required message of
  ours still in another team's `new/` after 10 minutes (`mail.UNRECEIVED_SECONDS`), or at once while that team is
  AWAY: `not received by T (AWAY: why): subject (REPLY NEEDED, message M, sent T)`, the member `mail.unreceived`; an
  FYI is not named. Received or not, while our reply-required messages wait on a team that is AWAY (each Job's
  `mail.waiting_on`, `{team: count}` from `mail.turn`; the mailbox's `teams_away`), status says `waiting for team T,
  which is AWAY: why (N reply-required messages of ours unanswered)` (`mail.waiting_away`). The TUI header says
  `N not received`. A new such line wakes `status --until-change`.
- **Cost.** Each status read lists this team's `sent/` and each registered team's `new/` by name, and opens only our
  own copy of a message still waiting there. The member holds no age, so the publisher's mark moves only when a
  message is received, crosses the 10 minutes, or a team's AWAY changes.

**What each side sees.** One rule on both sides (owner, 2026-12-25: like an email client, reading makes it read):
- **new** (for us) is the messages delivered to us that we have not read yet, closed thread or not, so a closing
  message is new for its receiver until read. Reading is `mail show --job J` (every incoming message it shows) and
  `mail receive` (every message it lists, an identical redelivery already in `done/` included, on the Job holding
  its post), or a reply of ours (the messages it answers). The output is written first: only what was written out
  is read, and a failed write reads nothing. Each read is one durable `baton.mail-read/1` post in the message's own
  thread, on this instance only, recorded once (`mail.mark_read`); a read on a closed Job is recorded too, and is
  copied with the history, so the message is not new again on the Job its thread continues on.
  `mail settle` also counts as read. An FYI read is then nothing.
- **reply owed** is a reply-required message delivered to us that no reply of ours answers, read or not. It stays
  in `new` and shows `REPLY` until our reply on that message, or until the thread is closed.
- **waiting** is our reply-required message that the other side has not answered; an FYI waits for nobody, and a
  closed thread has none.
- Every message sent before this release has no kind and reads as FYI: it waits for nobody and is owed nothing.
- Reading only clears `new`. It is not settlement: it never releases a Run's mail hold, never touches integration,
  and is never delivered to a worker. A worker getting mail inside its Run is delivery, not this team's read.
- Views never mark anything read: `status`, `status --json`, `status --until-change`, the publisher's snapshot, the
  TUI and the monitor only show the count. The instance's `for_us`, each Job's `mail.new`, the TUI's MAIL cell and
  Messages tab and `status --until-change` all follow this one count.

Both teams count the same messages, each from its own records. Here the serving manager receives (it reads
nothing):

| Step | Sender's instance | Receiver's instance |
| --- | --- | --- |
| Five questions sent, `--reply-required` | `5/0`; `5 waiting for other teams` | `5 waiting intake`; no Job yet |
| Received | unchanged | `5/5 REPLY`; `5 for us in 1 Job; 5 replies owed`; five `reply owed to` lines |
| Beta reads them (`mail show --job`) | unchanged | still `5/5 REPLY`: reading never clears a reply owed |
| One reply answering all five, `--reply-required` | the Job still `5/0`; `1 waiting intake` | `6/0`; `1 waiting for other teams` |
| The reply received | `6/1 REPLY`; `1 for us in 1 Job; 1 reply owed` | unchanged |
| A reply closing the thread (`--closes`, FYI) | `7/0`; nothing owed or waiting | `1 waiting intake` |
| The closing reply received | unchanged | `7/1`; `1 for us in 1 Job`; nothing waiting |
| Beta reads it (`mail show --job`) | unchanged | `7/0`; nothing for us or waiting; its mark `fyi` |
| An FYI tip sent and received | `1/0`; nothing waiting | `1/1` |
| The tip read | unchanged | `1/0`; nothing at all |

Each count change blinks the cell once (0BL), never while it stays.

"Waiting intake" counts every entry in the mailbox's `new/`, including one already recorded on a Job whose intake
stopped before moving it to `done/`. The serving manager receives them, or `mail receive` does while the stack is
stopped. A recorded message whose publication was interrupted counts as `publication not confirmed` on the sender
until the manager publishes its copy ("The manager's other mail chores"), or the send's rerun does. A send stopped
before recording waits for its rerun.

**Published and live counts.** Each view reads its own source:
- `status`, `status --for-us` and `status --json` read the stores live;
- `status --snapshot` replays the last publication;
- the TUI's Jobs list, its header and `f` read the publisher's snapshot while a publisher may be running, and
  otherwise read live;
- the Messages tab's count `T/N` is the Job's published mail, the same as its MAIL cell; the TUI counts no mail
  of its own. The tab's message list reads the Job's posts live.

Until the next publication a published view can differ from a live one. Right after a reply, the TUI list and the
Messages tab's count may still show `5/5` while `status` and the tab's message list show the reply.

**After a move.** The old instance no longer reads the team's mailbox:
- its `status` line says `team T; mailbox not read here:` and why;
- its TUI header says `mail unknown`;
- it shows no instance-level mail count.

Its Jobs keep their own counts from their records: the MAIL cell, its blinking and each Job's `Mail:` line.

The new instance counts the loaded Jobs' mail at once. It shows the messages still in `new/` as waiting intake until
it receives them.

## Delivery to workers

A Job's mail reaches the worker running its implementation, design and review stages in two ways, both rendered by
one renderer (`provider_policy/conversation.py`). Each message's head starts with its kind, `REPLY NEEDED` or `FYI`
(`mail.head`, derived from the record, so an earlier message says `FYI`). A message published during a turn
(`mail.message`, and so the harness catch-up) carries the same head after its record line (`mail.presented`); an
entry published before this release keeps its body.

**At launch.** The assignment context carries a `conversation` member: every mail post of the Run's Works, grouped by
thread with the other team named, each message with its id, direction, time, header and body. A thread this team
closed with a summary (`mail send --closes`) is delivered from that summary on; a closing message from the other team
shortens nothing. The prompt says plainly that these are messages from another team, not owner guidance or rulings.
Host and worker compose the same prompt, so the bound prompt digest agrees. A held stage gets the conversation at its
next launch, a resumed session at its resume.

**During a turn.** Mail published while the worker runs reaches its inbox as entries of kind `mail.message` (origin
`mail`, naming thread, team and message id); owner posts in the normal thread stay `main.ruling`. The harness
catch-up resumes the same session for entries the turn did not account for, so the message is handled in that
session. The phase-start page leaves out mail already in the conversation.

**Too long.** The bound is measured on exact bytes, never estimated: the worker measures the complete prompt it
assembles for its provider (task, stage, correction, conversation, inbox section and label) and, when the launch
carries mail and that prompt is over 64 KiB, does not launch the provider. Nothing is truncated; the host holds the
Run on the worker's refusal, and status shows DECISION
with the exits that run now: close each thread with a summary (`mail send … --closes --subject … --body-file …`),
offered only where that send would be accepted (this instance's mail set up, else `mail setup`; the other team
registered, else the other team runs `mail setup` on its instance), and `job cancel J --run R`; the cancelled Run
then offers `job replace-run` and `job finish` as any cancelled Run does. The worker places the conversation inline
in its turn's prompt. A prompt too long for one provider argument (more than 128 KiB, mail or not) travels on the
provider's standard input instead (Claude `--print` with no prompt operand, Codex `exec -`); nothing is refused for
its length. A turn with no mail is composed exactly as before.

**No false INTEGRATE.** Holding the mailbox's intake lock (the one `mail receive` and the serving manager's intake take,
so no message is received in between) from just before the delivery review's verdict is recorded until it is,
every post the Job holds is published to the Run and the Authority position is recorded with the verdict as the
cutoff, once; status, integration and a recovery compare each message's Authority position with that recorded
cutoff and never look again. With no mail set up nothing is received, no lock is taken and nothing holds the Run;
mail set up but unusable holds the acceptance until `mail setup` repairs it. Every message recorded before the acceptance
committed is up to the cutoff and holds INTEGRATE back until it is settled by name: a launch of the Run
delivered it (its id is in the delivered conversation), the worker's catch-up report names the inbox entry that
carries it, or the owner settles it. Nothing else settles a message: no closing message in either direction, no
later message, no reply, no summary. Mail recorded after the cutoff, whatever the ending's cleanup or a recovery
does later, goes to the Job's next Run. While held, status shows DECISION and the accepted candidate is refused
(`job finish`, integration recording) with exits: `mail settle` per message, and `job replace-run W --expect-run R …`
only while that command would admit the Run (the Run is the current selection; the new Run gets the messages at
launch). While a replacement is in progress the Run stays held and DECISION, names the replacement Run, and offers
only `mail settle`; settling the last message does not make it INTEGRATE while the replacement is pending (integration
still refuses it): it stays DECISION and offers `job withdraw-replacement` until the replacement is admitted. Once
the replacement supersedes it, the Run owes nothing:

    baton mail settle MSG --instance I --job J --reason "handled by phone" --request-id <uuid>

`mail settle` records an owner post `baton.mail-settle/1` in the message's thread and settles that one message for
every Run of the Job; nothing else is published or settled. A settled message also counts as read ("What each side
sees"); reading never settles. A rerun with the same request id is a replay; the same id
with different operands is refused.

## The format

### The envelope, `baton.mail/1`

The file is canonical JSON: sorted keys, no insignificant whitespace, UTF-8 text unescaped. The member set is
closed, and a duplicate member is refused.

| Member | Value |
| --- | --- |
| `schema` | `baton.mail/1` |
| `message_id`, `thread_id` | lowercase UUIDv4 |
| `in_reply_to` | list of 0-16 distinct message ids |
| `from` | `{team, job}`, where `job` is the sender's conversation Job or null |
| `to` | `{team}` |
| `subject` | one line, 1-200 characters and at most 360 bytes of UTF-8 |
| `regarding` | list of at most 8 distinct `{team, job}` |
| `closes` | `true`, present only when the message closes the thread |
| `reply_required` | `true`, present only when the sender asks for a reply (REPLY NEEDED); absent, the message is FYI. Never with `closes` |
| `created_at` | UTC time, `YYYY-MM-DDTHH:MM:SS.mmmZ` |
| `body` | nonblank text, at most 14 800 bytes of UTF-8 |

A team name follows the project-name rule. A Job reference is 1-64 letters, digits, `.`, `_` or `-`.

**Older instances.** An earlier release's envelope has no `reply_required` and parses here as FYI; an FYI composed
here carries none, so it parses on an earlier release byte for byte as before. An earlier release refuses the member,
so a reply-required message goes only to a team whose registry entry reads `baton.mail/1+reply_required` ("The
kind").

**Identities.** Every identity is derived from the request id (`authority.identity.derived`, the one derivation
the retired `job load` used too):
- the message id is `derived(request id, "mail")`;
- a new thread is `derived(request id, "thread")`;
- a captured Job's operation is `derived(request id, "capture")`.

The first message of a thread has `in_reply_to: []`. Every reply copies `thread_id` unchanged.

### The post

Each message is one Work discussion post in the thread `mail-<thread_id>` (41 characters), laid out as:
1. line 1, the record: canonical JSON of at most 1 024 bytes, with members `schema` (`baton.mail-post/1`),
   `message_id`, `thread_id`, `dir` (`in` or `out`), `team` (the other side), `in_reply_to`, `closes` and
   `created_at`, and `reply_required: true` only on a reply-required message (absent: FYI);
2. a header of at most 512 bytes: `Subject: S` and `From A to B`. The kind is not stored in it: every reader shows
   the head with the kind on its first line (`mail.head`, from the record);
3. a blank line;
4. the body.

The largest message is at most 16 339 bytes, inside the 16 384-byte post bound.

**Classification.** A post is mail only when it is in a `mail-*` thread and its line 1 is a valid record of that
thread. Anything else is ordinary discussion.

**Reserved thread names.** Names starting with `mail-` or `mailr-` (the later receipts) belong to `mail` commands.
`job thread open` and `job thread post` refuse them, naming `mail send --job J`, so owner guidance can never be read
as mail.

### The registry entry and the configuration

- `<registry>/<team>.json` (`baton.mail-registry/1`) holds exactly `{schema, team, mailbox, reads, instance, seen_at}`:
  every release on a host reads it, so a release never writes a member an earlier one does not read (Job 0K3).
  - `reads` lists the formats the team reads: `baton.mail/1` and, from the release that added the kind, `baton.mail/1+reply_required`.
  - `instance` is the instance.json reached through the team name (`<folder>/<team>/instance/instance.json`), so it
    stays right across a move. An instance without a team name records its own instance.json.
- `<instance>/config/mail.json` (`baton.mail-config/1`) holds `{schema, team, registry, mailbox, project}`.

Both files are mode 0600 and replaced atomically (`durable.replace`).

### The mailbox

```
<mailbox>/new/        other teams publish here
<mailbox>/done/       recorded on a conversation Job
<mailbox>/bad/        invalid, with <id>.reason
<mailbox>/outgoing/   this team's messages, written before publication
<mailbox>/sent/       after publication
<mailbox>/receipts/   receipts other teams publish to this team (later)
<mailbox>/broadcasts/ this team's broadcast records (mail send --to-all), made when it first broadcasts
```

Rules for every mailbox:
- **Private.** The mailbox and each of its directories is reached through no link, owned by this user, mode 0700.
  This is the one owned-path check, `provider_policy.home.private_directory`.
- **Writing.** A message file is mode 0600 and written with `durable.create`, so it is published once and never
  replaced.
- **Ownership.** Only the owning instance reads its mailbox. Other teams only publish into it.

## What comes later

- **Later.** Transition receipts and the worker outbox.
