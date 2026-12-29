# Instance dump format

An instance dump is what moves a whole Baton instance between releases: the
exporter writes it, the converter turns a dump of one release's versions into a
dump of the next one's, and the importer recreates the instance from a dump of
its own release's versions. This page describes the format, `baton.v12.instance-dump/1`,
for anyone reading, checking or converting a dump. Every Baton reader and writer
of a dump goes through one library and refuses anything this page does not
describe.

## The directory

A dump is a new directory outside every instance, mode 0700; every file in it
is mode 0600. Writing refuses an existing directory and a place inside the
instance. A dump holds:

- `MANIFEST.json`, written last: a directory without it is an unfinished dump,
  and no reader opens it;
- `parts/`, one entry per part, at a place fixed by the part's name and kind:

| Kind | What it carries | Entry |
| --- | --- | --- |
| `store` | a SQLite database (`db/*.sqlite3`) | the directory `parts/NAME/` |
| `document` | a JSON, JSON-lines or text file, its bytes unchanged | the file `parts/NAME` |
| `tree` | a directory tree (workspaces, attempt rooms, repositories) | the archive `parts/NAME.tar` |

A part's name is a normalized relative path (`db/authority.sqlite3`,
`config/pool.json`, `state/workspaces`): no `.` or `..` component, never
absolute, and no part's name or entry equals or lies inside another's (a tree
`repo`, whose entry is `parts/repo.tar`, and a document `repo.tar` cannot both be
in one dump). Nothing else is in a dump:
a file the manifest does not name refuses the dump.

## The manifest

One UTF-8 JSON object with exactly these members; any other member, a missing
one or a member given twice refuses the dump.

| Member | Meaning |
| --- | --- |
| `schema` | always `baton.v12.instance-dump/1`; it changes only by its own registered converter step |
| `versions` | each part's name and version: the dump's version. An optional part the instance does not have is simply absent |
| `parts` | the parts in name order, each as below |
| `digest` | the sha256 (hex) of the canonical JSON of `parts`: the integrity of the whole dump, never a comparison |
| `identity` | the instance's declared identity fields (destination, instances root, project and team names, Authority UUID, host name, other roots and filesystem identities the records hold), `runtime` (the digest of the runtime the instance is installed with) and `exported_at` |
| `converted` | the ids of the converter steps applied, in order; empty from an exporter |
| `exporter` | the VERSION of the build that wrote the dump, or null; a stamp, never consulted for compatibility |

Every part has `name`, `kind`, `source` (its place in the instance, relative to
the instance directory), `version`, `bytes` and `sha256`; a store part also has
`rows` and `files`. No other member is accepted.

| Member | Meaning |
| --- | --- |
| `version` | a store's own stamp, `<store kind>/<schema version>` from its `meta` table; a document's in-band `schema` member (every line of a journal agreeing); a tree's layout stamp. A part with no stamp is at `baton.v12.unstamped/1`, whichever release exported it: a dump carries schema versions only, never a release. Nothing is dumped without a version |
| `bytes`, `sha256` | the entry's size and the sha256 (hex) of its bytes; for a store, the total size and the sha256 of the canonical JSON of `files` |
| `rows` | a store's tables and the number of rows of each |
| `files` | a store's files, each with its `bytes` and `sha256` |

Every read of a dump checks the manifest's shape, that `versions` is each part's
version, the `digest`, and every file's size and sha256. A changed byte anywhere
refuses the dump, naming the part.

## A store part

The database is carried logically, never as a page copy, so two dumps of the
same rows are the same bytes and a restored database dumps again to identical
bytes.

- `schema.sql`: every `sqlite_master` entry with SQL, in restoration order
  (tables, then indexes, then triggers, then views, each kind in name order),
  each as a line `-- <type> <name>` (the name as an ASCII JSON string, so any
  identifier reads back exactly; records end at a line feed only) followed by its statement and `;`.
  SQLite's own objects are not entries: autoindexes have no SQL,
  `sqlite_sequence` is created by SQLite itself for an `AUTOINCREMENT` table
  (and may not be created by a statement), and the `sqlite_stat` tables are
  ANALYZE statistics, derived and not carried. Any other `sqlite_` object, a
  virtual table, a WITHOUT ROWID table and a store that sets the
  `user_version` or `application_id` header refuse the dump, naming it.
- `<table>.jsonl`: one line per row in rowid order, the object
  `{"rowid": N, "values": {COLUMN: [TYPE, VALUE], ...}}`, keys sorted, no
  spaces. TYPE is SQLite's storage class of that value:

| TYPE | VALUE |
| --- | --- |
| `integer` | the JSON integer |
| `real` | the exact value in hexadecimal floating point (`0x1.5555555555555p-2`, `inf`, `-0x0.0p+0`) |
| `text` | the JSON string (the store's text must be UTF-8, or the dump refuses naming the row) |
| `blob` | the bytes in base64 |
| `null` | null |

  The rowid is carried for every table, so every journal order survives.
  Generated columns are derived from the others and are not carried.
- `sqlite_sequence.jsonl`: the rows of `sqlite_sequence`, `{"name", "seq"}` in
  name order (empty when the store has no `AUTOINCREMENT` table).

A store is restored into an empty database in one transaction: the tables of
`schema.sql`; every table's rows with their rowids; `sqlite_sequence` replaced
by its dumped rows, so each counter is the source's and never one a replayed
insert advanced; then the rest of `schema.sql` (indexes, triggers and views).
Every row, the `meta` table's last, is in before any trigger exists, so no
trigger fires for a replayed row. Foreign keys are not enforced while it runs.

## A document part

The file's bytes, unchanged. Its version is its in-band `schema` member: the
whole document's when it is one JSON object, else the one `schema` every line of
a JSON-lines journal carries. A document with no stamp, and a journal whose
lines disagree (each line keeps its own), is at `baton.v12.unstamped/1` (never
a release label); the dump is never refused for it.

## A tree part

A PAX archive of the tree as it is, git repositories included byte for byte:

- the root is the first member, `.`; every directory comes before its entries
  and the names in each directory are sorted;
- each member keeps its mode, size and numeric owner and group; owner and
  group names are empty;
- the exact modification time is the member's `BATON.mtime_ns` header
  (nanoseconds, negative before 1970); the ordinary header holds its whole
  seconds;
- regular files, directories, symbolic links and hard links (a link to an
  earlier file) are the only member types; any other file refuses the dump,
  naming it.

Archiving the same tree twice gives the same bytes. A tree is restored at a new
directory: its members are checked first (normalized names in the archive's
order, every member inside a directory of the tree, never below a link, a hard
link only to an earlier file), then extracted with their modes, owners (when
restored by root) and exact modification times, so the restored tree archives
to the same bytes again.

## Checking a dump

`instance check-dump DIR` checks a dump with the running release and changes
nothing. The dump is a modular container, so the check keeps no schema of its
own. It checks the container: the manifest, every digest, each part's version
(one this release reads) and its kind. Then it hands each part to its owner:

- a store is restored, and must carry the `schema_version` its manifest entry
  says and exactly the tables, indexes, triggers and views its owner's schema
  creates, each with its owner's whole definition (columns, keys, constraints),
  compared as the stores' own upgrades compare them; every foreign key its schema
  declares must resolve;
- a JSON document must carry the schema tag its manifest entry says, and where
  its owner has a validator (the code that reads the document at startup), that
  validator must accept it;
- a tree must pass the dump format's archive checks.

Then the round trip re-exports what was read and compares the bytes, so a change
that no owner looks at is still found. A part whose owner has no validator is
covered by the round trip only. A part whose files are damaged (missing, or not
a regular file) goes to no owner. The check reads only the dump: an owner's
checks of the host it runs on (its paths, user, home, stores) are not asked, so
a valid dump passes on a host that has none of the original paths.

The command prints one line per part: its name, the version the manifest's
`versions` records, and the checks that ran on it (the store check with the
steps it took, the owner's validator by name, or `round trip only (no version
recorded)`). It then prints each violation on its own line by part, record
(file, line and rowid, or the archive member) and field, with one of these
words: `digest mismatch`, `damaged`, `unknown part`, `missing required part`,
`unknown schema version`, `wrong kind`, `wrong type`, `unknown field`, `missing
required field`, `unknown record kind`, `refused by its owner`, `round-trip
difference`. It suggests no repair. It exits 0 when the dump validates and 1 when
it does not; `--json` prints one document (`dump`, `valid`, `violations`,
`sealed`, `parts`). `instance convert` and the importer run the same check on
their input.

A dump is never edited on the normal path, but a team may transform one on
purpose with its own tools, for example to take a newer release's dump into
this release's schema. `instance check-dump DIR --seal` then writes the dump's
integrity digests (each file's byte count and sha256, each store part's tables
and row counts, the manifest's `versions` and `digest`) when every check but the
digests passes, and writes nothing otherwise. A fault a seal cannot answer -- a
missing, unlisted or linked file -- is reported as `damaged`, not `digest
mismatch`, so `--seal` refuses it too. The digests catch accidental
corruption; they are not a lock against the operator.

## Importing a dump

`instance import --input DUMP [--distro DIR]` recreates the instance exactly as
the dump describes it, as if export and import had simply run. It checks the
dump as `instance check-dump` checks it, then writes the instance at the dump's
own destination, which must be free: move the old instance aside first (it is
stopped and exported, and is never served again). Until the path slice of Job
0EI, another `--destination` is refused. When the instance has a team name, the
name must be free to name it: it may still name the team's earlier instance only once that one is stopped.

The importer installs its own runtime the way the installer does, then writes
every part as dumped: documents byte for byte, trees from their archives, stores
from their schema and rows. It rebinds, remaps and repairs nothing. Modes do not
travel in the format, so every restored document and store is private to the
owner (0600); a tree's members keep their archived modes. A part from beside the
instance is written at its recorded place when nothing is there.

The selector `instance.json` is not a part: it describes only one installation
(its runtime, the instant it was prepared, its destination). The dump carries its
logical members (the Authority UUID, the channel, the team name and its
predecessor) as `instance-identity.json`, and the importer writes the selector
for its own runtime from them, as an installation does. So a runtime of the same
bytes in another directory imports the same dump.

Its last check is the round trip: before anything is published, it exports the
new instance (reading the selector it has not yet published) and compares the
artifacts (the manifest's `versions`, `parts` and `digest`) with the dump's. Any
difference refuses, naming each part and member. One kind of part is left out
of the comparison: a record inside the runtime (its `worker-images.json`) is the
runtime's own, so the import never writes it, and when the dump's `identity`
names another runtime than the one importing it (or none), the dump holds the
old runtime's record and the new instance its new runtime's, so that part is not
compared. A dump of an instance on the same runtime is compared whole. A refused import leaves no
instance and no temporary file; anything it could not remove is named with the
command that removes it. Every refusal prints the team's two exits: start the
old instance again on its old release, or retry the move with a later release,
mailing the maintainers the refusal.

The import never refuses because of what the records say. Once the round trip
passes, each attempt that holds only records (one that never started, or an
ended attempt of a cancelled Run whose cleanup owes only its workspace token) is
listed in `imports.jsonl`, which describes this installation and is never
exported; then the selector is published and the team name moved to the
instance. The new runtime's first start settles each listed attempt as it
settles what a deploy carried. A worker whose image this host lacks does not
refuse the import. Credentials were never carried: each worker's account logs
in again. Nothing is started; the import prints the start
command. The integration store is created by the first start, so an instance
that was installed and never started is moved without one.
