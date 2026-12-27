# Stay in the loop: wait for mail and Job changes

A copilot that steers an instance has to notice when another team writes or a Job moves. Nothing pushes it a notice: it keeps one wait running, reads what changed, acts on it, and waits again. Do not write a watcher of your own that rereads the status text; use this wait.

```sh
baton-v12-stack status --instance I --until-change --timeout 1800
```

It returns as soon as mail for us appears or rises, a Job appears or disappears, or a Job's status word, phase or route changes, and prints one line per change (`0AC: mail new 0 -> 1`, `0AB: QUEUED -> IN PROGRESS`). Its exit says what to do next:

- **0**: something changed. Read it (below), act, then wait again.
- **3**: 1800 seconds passed with no change. Wait again.
- **2**: the snapshot could not be read. Run the plain read, which says why:

```sh
baton-v12-stack status --instance I
```

Both kinds of message wake the wait: an FYI and a REPLY NEEDED message each raise the Job's new mail. The exact rules of the wait (what counts as a change, `--json`, `--snapshot`, choosing Jobs) are in INSTALL's [Waiting for changes (copilots)](../../INSTALL.md#waiting-for-changes-copilots).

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

Then start the wait again. A copilot keeps that wait running for as long as it serves the instance; a turn that ends without one misses the next message.
