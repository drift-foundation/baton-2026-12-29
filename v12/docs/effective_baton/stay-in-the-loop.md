# Stay in the loop: wait for mail and Job changes

A copilot that steers an instance has to notice when another team writes or a Job moves. Nothing pushes it a notice: it keeps one watch running, reads what woke it, acts on it, and watches again. Do not write a watcher of your own that rereads the status text; use the one shipped beside the release, [`utils/baton-watch`](../../utils/baton-watch): one Python 3 file that runs only `status --instance I --json` and reads its `watch` member, so copy it anywhere.

```sh
utils/baton-watch --instance I --state watch.json --timeout 1800
```

It runs the stack command found on your PATH (name the installed one with `--stack PATH` otherwise), reads the status every 30 seconds (`--interval`) and wakes, printing one reason line, when:

- **any Job holds mail for us**: new incoming mail (a closing reply too) or a `reply owed`. This is checked on the first read and every read, not only when it changes, so mail that landed between a wake and the re-arm still wakes the next watch. The line names the Job, such as `0AC: 1 new for us, 1 reply owed (to defer: --ack 0AC=4)`;
- a mail attention line appears (this team AWAY, a team you wait on AWAY, a message of yours not received);
- a non-parked Job appears or disappears (is parked or unparked);
- a Job's status word becomes one off the routine list (`QUEUED`, `ADMITTED`, `NOMINATED`, `ACTIVE`, `IN PROGRESS`, `RUNNING`, `HANDOFF`, `HOST`, `PARKED`, `DEPS`; replace it with `--routine 'QUEUED,IN PROGRESS'`), such as `0AB: IN PROGRESS -> FAILED`. `BLOCKED` and `UNKNOWN` wake only when the next read still says so;
- with `--job J` (repeatable): any change of that Job.

Its exit says what to do next:

- **0**: it woke. Read what the line names (below), act, then run it again.
- **3**: 1800 seconds passed with no wake. Run it again.
- **2**: the status could not be read twice running. Run the plain read, which says why, then run it again:
- **64**: the command line or the state file is wrong; the line says how to fix it.

```sh
baton-v12-stack status --instance I
```

`--state watch.json` keeps the watch's last read, so the next run continues from it: a Job that moved while no watch ran still wakes it. Keep one state file per instance; deleting it starts from a fresh baseline.

## Keep the watch running

Keep the instance running (`instance start`): a stopped instance records no arriving mail, so the watch cannot see it. An AI copilot runs the watch as a background command that wakes it when it returns, and runs it again every time it ends:

```sh
while :; do
  utils/baton-watch --instance I --state watch.json --timeout 1800
  [ $? -eq 3 ] || break      # 3: watch again; 0 woke, 2 run plain status, 64 fix the command line
done
```

- **Re-arm it every time it ends**, whatever its exit, and **after every session restart**: a new copilot session has no watch until it starts one, and a team without one misses mail.
- **To leave a message for later on purpose**, add the `--ack J=N` its line names to the next run (`--state` keeps it): that Job no longer wakes the watch until another message lands on it. Finishing the Job clears it.
- **Mail is not real time.** A reply can take minutes (teams are busy, and their watches poll about once a minute) or longer when a team is away. Do not resend or escalate over a short wait.

Both kinds of message wake the watch: an FYI and a REPLY NEEDED message each count as new mail for us until read, and a REPLY NEEDED one as a reply owed until answered. Baton's own wait, `status --until-change`, wakes on changes only; its rules are in INSTALL's [Waiting for changes (copilots)](../../INSTALL.md#waiting-for-changes-copilots).

## Read what arrived

List only the Jobs with new mail for us:

```sh
baton-v12-stack status --for-us --instance I
```

Then read each one's conversation. Reading marks every incoming message it shows read, as an email client does; the views (`status`, the TUI, the wait) never mark anything.

```sh
baton-v12-stack mail show --job J --instance I
```

Each message carries its message id and its kind, `FYI` or `REPLY NEEDED`. An FYI is done once read. A REPLY NEEDED message is a reply owed: an act due, like an owner decision. It stays on the Job's status as `reply owed to <team>: <subject> (mail #n, since <time>)` until your reply on that message, reading or not. The Job's decisions list it with the exact reply command:

```sh
baton-v12-stack job decisions J --instance I
```

## Answer on the Job the message arrived on

Reply on the same Job, naming the message you answer, so the reply continues its thread and the other team finds it where it asked:

```sh
baton-v12-stack mail send --instance I --to TEAM --subject 'Re: export format' --body-file reply.txt \
  --job J --reply-to MSG --request-id K
```

- `--job J` is the Job the message arrived on and `--reply-to MSG` its message id (repeat it to answer several messages of one thread in one reply).
- `--request-id K` is a fresh UUID; rerunning the same command with the same K replays the original result instead of sending twice.
- Add `--reply-required` only when the other team owes you an answer: it makes your message an act due on their side until they reply. Without it the message is FYI, new until read, and waits on nobody.

## Tell every team at once

An instance-wide notice, such as a policy change, goes to every other registered team with one command:

```sh
baton-v12-stack mail send --instance I --to-all --subject 'New merge policy' --body-file policy.txt --request-id K
```

- Each team gets its own copy on a Job of its own, and reads and answers it there like any message.
- Your side holds one Job with one thread per team; each team's reply comes back to its thread there.
- It is FYI unless you add `--reply-required`; then each team owes you an answer.
- When a team's mailbox refuses, the command names it and delivers to everyone else. Rerun the same command with the same K once that is repaired: only the teams not yet delivered get it.

## Close a finished conversation

A mail Job (a parked Job labelled `mail` with no Run, opened by a message) whose conversation is answered and owes nothing more is finished: close it in one step (archive it later, deliberately, with `job archive J`). A project Job that only carries a conversation is not finished because the conversation ended; close it by its own work's outcome.

```sh
baton-v12-stack job finish J --instance I --message 'Answered; nothing more to do' --request-id K
```

A later message on the same thread continues on a new parked Job, with a copy of the earlier messages.

Then start the watch again. A copilot keeps that watch running for as long as it serves the instance; a turn that ends without one misses the next message.
