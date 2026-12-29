"""THE CANDIDATE: which files of a line's working copy are its content (0EK).

Owner rule (2026-12-27): the candidate is every regular file and symlink in
the working copy -- nested repositories' files included, every `.git` entry
excluded -- minus what the project's ignore rules exclude. Empty directories
contribute nothing. `walk` is the one place this is decided: the host's
`checkpoint_profiles.ignored_paths` (what capture skips) and the worker's turn
measurement both ask it, and this package ships to both.

Like the rest of this package it starts no process: the caller hands in `ask`,
its own Git's answer to which of a level's entries the ignore rules exclude.
"""

import os
import stat

# How many directory levels are walked; deeper content is neither listed nor
# asked about (09A's bound on asking, kept).
DEPTH = 64
IGNORE_FILE = ".gitignore"


def walk(workspace, ask, tracked):
    """The working copy's candidate files and its ignored entries.

    Level by level from the root, without following links: every `.git`
    entry is skipped (a nested repository is entered like any directory),
    and each level's entries -- files and links by path, directories ending
    in `/` -- are handed to `ask`, which answers the ignored ones, or None
    when its Git cannot answer. A level with no entries ends the walk, so
    `ask` is never handed nothing. An ignored directory is not entered. A
    `.gitignore` file is never ignored (capture copies every one), nor is a
    directory holding a path in `tracked()` (the caller's Git's tracked
    paths, asked once, when the first level has entries).

    Answers `(files, ignored)`: the candidate files and links, in walk
    order, and the set of ignored entries; or None when `ask` could not
    answer.
    """
    files, ignored, held, level = [], set(), None, [""]
    for _depth in range(DEPTH):
        entries = []
        for directory in level:
            try:
                listing = os.scandir(os.path.join(workspace, directory) if directory else workspace)
            except OSError:
                continue
            with listing:
                for one in listing:
                    if one.name == ".git":
                        continue
                    mode = one.stat(follow_symlinks=False).st_mode
                    if stat.S_ISDIR(mode):
                        entries.append(directory + one.name + "/")
                    elif stat.S_ISREG(mode) or stat.S_ISLNK(mode):
                        entries.append(directory + one.name)
        if not entries:
            break
        if held is None:
            held = {one[:index + 1] for one in tracked() for index, ch in enumerate(one) if ch == "/"}
        asked = ask(sorted(entries))
        if asked is None:
            return None
        hit = {one for one in asked if one not in held and one.rstrip("/").rsplit("/", 1)[-1] != IGNORE_FILE}
        ignored |= hit
        files.extend(one for one in sorted(entries) if not one.endswith("/") and one not in hit)
        level = sorted(one for one in entries if one.endswith("/") and one not in hit)
    return files, ignored
