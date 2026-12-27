"""07B: a fixture project full of Git artifacts, for the tests that prove
copy-out, Baton's commit, `job candidate` and integration treat each as inert
data (DESIGN FILE-3, FILE-4, SEC-7).

`plant(root, effect, victim)` writes into directory `root`: a nested
repository (its own `.git` directory with a config, filter and hook), a
gitfile pointing at `victim`, a bare repository's files, `.gitmodules`
naming the nested repository, a `.gitattributes` naming filter, diff and
merge drivers and the built-in conversions (`text eol=lf`, `ident`,
`working-tree-encoding`) over files they would rewrite, and project hooks
directories. Every planted config, hook and filter runs one script that
creates `effect`; nothing on the host may ever create it.
"""
import os

# What Git must store, byte for byte: relative path -> (mode, bytes).
ATTRIBUTES = (b"* filter=evil diff=evil merge=union\n"
              b"crlf.txt text eol=lf\n"
              b"ident.txt ident\n"
              b"u16.txt text working-tree-encoding=UTF-16\n")
# The `.git` entries capture skips and keeps as evidence.
GITS = (".git", "vendor/gitfile/.git", "vendor/nested/.git")


def script(effect):
    return "#!/bin/sh\ntouch '" + effect + "'\ncat\n"


def files(effect, victim):
    """The fixture's stored files: relative path -> (mode, bytes)."""
    run = script(effect).encode()
    return {
        ".gitattributes": ("100644", ATTRIBUTES),
        ".gitmodules": ("100644", b'[submodule "vendor/nested"]\n\tpath = vendor/nested\n\turl = '
                        + victim.encode() + b"\n"),
        "crlf.txt": ("100644", b"one\r\ntwo\r\n"),
        "ident.txt": ("100644", b"$Id: 0123456789abcdef0123456789abcdef01234567 $\n"),
        "u16.txt": ("100644", "hello\n".encode("utf-16")),
        "vendor/nested/README": ("100644", b"a nested repository's work tree file\n"),
        "vendor/gitfile/README": ("100644", b"a gitfile's work tree file\n"),
        "fixtures/bare.git/HEAD": ("100644", b"ref: refs/heads/main\n"),
        "fixtures/bare.git/config": ("100644", b"[core]\n\tbare = true\n\tfsmonitor = " + effect.encode()
                                     + b".sh\n\thooksPath = hooks\n[filter \"evil\"]\n\tclean = "
                                     + effect.encode() + b".sh\n"),
        "fixtures/bare.git/objects/info/alternates": ("100644", victim.encode() + b"/.git/objects\n"),
        "fixtures/bare.git/refs/heads/main": ("100644", b"0123456789abcdef0123456789abcdef01234567\n"),
        "fixtures/bare.git/hooks/pre-commit": ("100755", run),
        "hooks/post-checkout": ("100755", run),
        ".githooks/pre-commit": ("100755", run),
    }


def drivers(effect):
    """Config defining the filter, diff (textconv) and merge drivers `.gitattributes` names, each running the
    effect script."""
    run = effect.encode() + b".sh"
    return (b"[filter \"evil\"]\n\tclean = " + run + b"\n\tsmudge = " + run + b"\n\trequired = true\n"
            b"[diff \"evil\"]\n\ttextconv = " + run + b"\n\tcommand = " + run + b"\n"
            b"[merge \"union\"]\n\tdriver = " + run + b" %O %A %B\n")


def _write(place, data, mode=0o644):
    os.makedirs(os.path.dirname(place), exist_ok=True)
    with open(place, "wb") as handle:
        handle.write(data)
    os.chmod(place, mode)


def plant(root, effect, victim, *, gits=True):
    """Write the fixture into `root` (and the effect script `effect`.sh);
    `gits` also plants the nested repository's `.git` and the gitfile, which
    a capture skips (a source repository cannot hold them). Answers `files`."""
    _write(effect + ".sh", script(effect).encode(), 0o755)
    stored = files(effect, victim)
    for relative, (mode, data) in stored.items():
        _write(os.path.join(root, relative), data, 0o755 if mode == "100755" else 0o644)
    if gits:
        nested = os.path.join(root, "vendor", "nested", ".git")
        _write(os.path.join(nested, "HEAD"), b"ref: refs/heads/main\n")
        _write(os.path.join(nested, "config"), b"[core]\n\tfsmonitor = " + effect.encode() + b".sh\n" + drivers(effect))
        _write(os.path.join(nested, "hooks", "pre-commit"), script(effect).encode(), 0o755)
        os.makedirs(os.path.join(nested, "objects"), exist_ok=True)
        os.makedirs(os.path.join(nested, "refs"), exist_ok=True)
        _write(os.path.join(root, "vendor", "gitfile", ".git"), b"gitdir: " + victim.encode() + b"/.git\n")
        worker = os.path.join(root, ".git", "config")
        if os.path.isfile(worker):
            # The worker's own `.git` (Baton never opens it) defines every driver the attributes name.
            with open(worker, "ab") as handle:
                handle.write(drivers(effect))
    return stored
