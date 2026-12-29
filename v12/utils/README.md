# Optional host utilities

These files are a convenience a release carries; they are not part of the Baton runtime, its
installation or any of its dependencies, and nothing in Baton runs them. A host keeps its own policy;
use them only if you want to.

`tmp-ttl-clean.sh` is the cleaner behind the per-team `/tmp/<team>/ttl/<bucket>/` rule. A team puts
disposable scratch in `/tmp/<team>/ttl/15m/`, `1h/`, `4h/` or `1d/` (creating those folders itself),
and the cleaner deletes an entry directly inside a bucket (a file, a link or a whole folder, dotfiles
included) once nothing inside it has changed for the bucket's time: idle time, not age, so an
active run keeps its entry. It looks only at those four folder names, exactly `/tmp/*/ttl/<bucket>`,
and skips a bucket whose team, `ttl` or bucket folder is a symbolic link. An entry it cannot fully
read is kept. It creates nothing and touches nothing else.

`just release` places this folder unpacked and read-only in every release, so run it from cron
through the release root's `current` link, which every release moves to the highest certified
version (never a versioned folder, which may be purged):

```
*/5 * * * * /bin/sh <release root>/releases/current/utils/tmp-ttl-clean.sh
```

`<release root>` is the absolute directory the releases are kept in (`BATON_RELEASE_ROOT`, by
default `opt/baton` in the home directory of the user who cuts them). An optional first operand
names another root to look under instead of `/tmp`.
