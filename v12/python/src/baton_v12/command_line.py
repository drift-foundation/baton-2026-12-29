"""07Z: THE ONE renderer of an installed Baton command a human is told to run.

Every printed command is an argv first -- the installed executable and the
EXACT words -- and its text is `shlex.join` of that argv, so a paste splits
back into exactly those words. Nothing else spells the executable, quotes a
word or joins words into a command (`tests.manager.test_source_boundary`
scans for hand-built command text). A `<placeholder>` word is a word like
any other: quoted, so a shell never reads it as a redirection.

`tools.command_errors.installed_argv` (exits carried as data) and
`tools.pool.template` build on `argv`; prose naming a command inline uses
`text`.
"""
import contextvars
import os
import re
import shlex
import sys
import uuid

COMMAND = "baton-v12-stack"


def frozen():
    """Is this process the bundled command (PyInstaller sets both) rather than an interpreter?"""
    return bool(getattr(sys, "frozen", False)) and hasattr(sys, "_MEIPASS")


def executable(bundled=None):
    """The installed command a reader pastes: the running bundle itself when frozen, so a release user holding no
    checkout runs it as printed; from source, the installed command's name. `bundled` is the tools layer's own
    answer to `frozen` (`tools.stack_command.frozen`, which delegates here), passed so that one decision holds."""
    return as_invoked(sys.executable) if (frozen() if bundled is None else bundled) else COMMAND


def as_invoked(real):
    """0DP (owner 2026-12-26): the path the operator ran this program by (`sys.argv[0]`, found on PATH when bare) when
    it is the file REAL, absolute but its links kept; else REAL. A project name is a link repointed at each move to a
    new release directory, so a printed command naming the link still runs after the move."""
    import shutil
    given = sys.argv[0] if sys.argv and sys.argv[0] else None
    found = given if given is None or os.sep in given else shutil.which(given)
    if found and os.path.realpath(found) == os.path.realpath(real):
        return _absolute(found)
    return real


def _absolute(path):
    """PATH made absolute against the working directory WITHOUT collapsing `..` (review r2 EDGE: after a link, `..` is
    the kernel's to resolve; `abspath` could print a path that does not exist)."""
    return path if os.path.isabs(path) else os.path.join(os.getcwd(), path)


def _shown_selector():
    """0DP: (resolved path, path to print) of this invocation's selector (`SELECTED`, as the operator gave it) when it
    was reached through a link; else None. Reads resolve the selector (`tools.stack_command.selected`); only what is
    printed keeps the link."""
    held = SELECTED.get()
    if not held or placeholder(held):
        return None
    real, shown = os.path.realpath(held), _absolute(held)
    return (real, shown) if real != shown and os.path.realpath(shown) == real else None


def shown_path(path):
    """0DP: PATH as printed -- this invocation's selector, or a path inside its instance directory (the installed
    command), spelled through the link the operator reached it by (`_shown_selector`); any other PATH unchanged."""
    linked = _shown_selector()
    if linked is None or path is None:
        return path
    real, shown = linked
    text, real_dir, shown_dir = str(path), os.path.dirname(real), os.path.dirname(shown)
    if text == real:
        return shown
    # J12: idempotent. A path already under a linked SHOWN_DIR is already spelled through the link (a resolved path
    # holds no link), even when that link lies inside REAL_DIR itself; it is never prefixed again.
    if shown_dir != real_dir and (text == shown or text.startswith(shown_dir + os.sep)):
        return path
    if text.startswith(real_dir + os.sep) and os.path.realpath(shown_dir) == real_dir:
        return shown_dir + text[len(real_dir):]
    return path


SELECTOR_FLAG = "--instance"


def printed(command, words):
    """0DP: THE argv a reader is shown of COMMAND (an executable) with WORDS: the executable and the `--instance`
    operand (alone or attached) by `shown_path`, never another operand (a message naming the path stays as written)."""
    words = [str(word) for word in words]
    for at, word in enumerate(words):
        name, joined, value = word.partition("=")
        if at and words[at - 1] == SELECTOR_FLAG:
            words[at] = str(shown_path(word))
        elif joined and name == SELECTOR_FLAG:
            words[at] = name + joined + str(shown_path(value))
    return [str(shown_path(str(command))), *words]


def argv(words, bundled=None):
    """The argv of the installed command with these exact words (`printed`)."""
    return printed(executable(bundled), words)


def text(words, bundled=None):
    """The one printed line of the installed command with these exact words."""
    return shlex.join(argv(words, bundled))


# 05L-D round 4: a command the owner must complete first is a TEMPLATE; its label names the words to replace and never
# says the line runs as shown (`tools.job_observation` reads it from here: one definition).
TEMPLATE_FACT = "Template, not runnable as shown; first replace "


def template_label(fill):
    """The label of a template command line: it names each placeholder word the owner replaces."""
    return TEMPLATE_FACT + " and ".join(str(word) for word in fill) + ": "


def fill_of(words):
    """Each `<placeholder>` word a template leaves for the owner, once, in order."""
    return list(dict.fromkeys(str(word) for word in words if placeholder(str(word))))


def named(argv, fill=None):
    """THE ONE rendering of a command named INSIDE prose: its line in backticks, after the template label when it has
    words to fill (`fill`, default: its own `<placeholder>` words) -- never said to run as shown when it does not."""
    fill = fill_of(argv) if fill is None else list(fill)
    return (template_label(fill) if fill else "") + "`" + shlex.join(shown_argv([str(word) for word in argv])) + "`"


# 08Z: the printed command line of an exit, here in `src/` so the one exits renderer (`baton_v12.exits.lines`) that the
# manager's own log, every CLI and every status reader print through uses it (`tools.job_observation` reads these names).
COMMAND_FACT = "Run exactly as shown: "
# 0BBJ (review r2 C-d): THE notice a reader prints in place of a command that is not one printable line.
WITHHELD_COMMAND = "(this command is withheld: it is not one printable line)"
MAX_LINE = 2048


def one_line(message):
    """A bounded diagnostic line: terminal controls and newlines escaped, the whole bounded to `MAX_LINE`."""
    text = str(message)
    truncated = len(text) > MAX_LINE
    text = "".join(char if char.isprintable() else ascii(char)[1:-1] for char in text[:MAX_LINE])
    return text[:MAX_LINE - 3] + "..." if len(text) > MAX_LINE or truncated else text


def verbatim(value):
    """02Y R2: a printed shell command, VERBATIM -- never escaped, because escaping would change what a paste runs.
    A value that is not one printable line is withheld instead (None)."""
    if type(value) is not str or not value or any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value):
        return None
    return value


def is_argv(value):
    """Whether VALUE is an exit's command: a non-empty list of words."""
    return type(value) is list and bool(value) and all(type(word) is str for word in value)


def argv_text(argv):
    """R144: THE ONE printed line of an exit's argv (`shlex.join`, then `verbatim`), or None when it is not an argv
    or not one printable line."""
    return verbatim(shlex.join(shown_argv(argv))) if is_argv(argv) else None


def shown_argv(argv):
    """0DP review r2: a PREBUILT argv as printed (`printed`: its executable and `--instance` through the link the operator
    gave), so every exit and every command named in prose keeps the typed selector, whoever built the argv. Review r4
    (owner rule): an argv an owner built on the bare name (`COMMAND`) names the installed command as invoked
    (`executable`), never a name resting on PATH."""
    if not argv:
        return argv
    return printed(executable() if argv[0] == COMMAND else argv[0], argv[1:])


def command_text(command):
    """R144 (owner rule 2026-12-21: every place that shows a refusal or a decision prints its exit commands): THE ONE
    printed line of an exit's `command`, whichever shape its owner published -- an argv (`argv_text`), or a line an
    older owner journalled whole (a credential hold's, a cost tier nomination's), verbatim -- or None when it names
    none or is not one printable line. Every status, TUI and CLI reader of exits prints through it."""
    return argv_text(command) if type(command) is list else verbatim(command)


def command_fact(shown, fill=None):
    """THE ONE printed line of a command a reader is told to run: a template (`fill`, its words to replace) under its
    template label, else the line that runs exactly as shown (`COMMAND_FACT`)."""
    return (template_label(fill) if fill else COMMAND_FACT) + shown


def inline(words, bundled=None):
    """082: `named` for the installed command with these exact words."""
    return named(argv(words, bundled))


def option(flag, value, *, attached=False):
    """09J: the words of option FLAG with VALUE, joined (`--project=-release`) when VALUE begins with "-": spelled
    apart, the installed parser reads such a value as an option. ATTACHED joins them always (one word, the spelling
    the own-instance default hands a leaf parser, whatever VALUE holds). THE ONE rule (`tools.command_errors.option`)."""
    value = str(value)
    return [flag + "=" + value] if attached or value.startswith("-") else [flag, value]


def given_start_words(job_id, kind, selector, *, request, body=None, candidate=None, verification=None, evidence=(),
                      provider=None, fresh_session=False):
    """THE ONE spelling of an owner Start's words from its operands (`owner_phase_start.start_words`' template, every
    status exit that starts a phase (0FB), and 0CC: the operator's own Start again with `--candidate
    <candidate.json>`, the FILE form, when it was given inline JSON). Each option value is spelled by the one rule
    (`option`), so `--body=-check` stays a body. Here (0FB; 0H7 review r3) so the status model's pending-Start retry
    names the same words (`baton_v12.job_manager.owner_phase_start` re-exports it)."""
    given = [("--instance", selector), ("--phase", kind), ("--request-id", request), ("--candidate", candidate),
             ("--verification", verification), *(("--evidence", one) for one in evidence), ("--body", body),
             ("--provider", provider)]
    words = ["run", "start-phase", job_id]
    for flag, value in given:
        words += option(flag, value) if value is not None else []
    return words + (["--fresh-session"] if fresh_session else [])


def operand(flag, value):
    """082: prose naming one option with its value (`--from 'a b.json'`), quoted by the one rule."""
    return shlex.join([str(flag), str(value)])


# 082: the selector word when no instance is known -- a template blank (`placeholder`), quoted like any word.
INSTANCE = "<instance.json>"
# 082 (review r1): the instance selector of THIS installed invocation, as the operator typed it. Set by the one reader
# of `--instance` (`tools.stack_command.main`) for the invocation's duration, so an owner below the CLI that names a
# command completes it with the operator's own instance; None outside an invocation (a serving thread), where the
# command stays a labelled template.
SELECTED = contextvars.ContextVar("baton_v12_selected_instance", default=None)


# 09K (owner 2026-12-23; copilot rule, round 3): THIS installed invocation's OWN instance -- the instance.json of the
# instance whose distro holds the running command -- resolved ONCE by the dispatcher (`tools.stack_command.main`) when
# the operator named no selection, and handed to exactly one leaf: the first selector-taking parser
# (`tools.command_errors.own_instance`) or the `job` router (`tools.job_finish.with_own_instance`), via `take_own`.
# None from a release's or a source run's command, whose leaves then refuse naming --instance.
OWN = contextvars.ContextVar("baton_v12_own_instance", default=None)


def take_own():
    """The dispatcher's own instance for the one leaf that takes it, then None (`OWN` holds the dispatcher's one
    resolver, asked here: the instance is read only when a leaf takes it)."""
    held = OWN.get()
    return held.pop()() if held else None


def instance(given=None):
    """THE ONE effective selector of a printed command: the caller's, else this invocation's (`SELECTED`), else the
    `<instance.json>` blank."""
    return given or SELECTED.get() or INSTANCE


def filled(words, **operands):
    """082: the exact words of one command-table entry (a tuple of words, each a `str.format` template). `{instance}`
    is the caller's selector, else this invocation's (`SELECTED`), else the `<instance.json>` blank; `{request_id}` is
    always a fresh request id, so the printed retry runs as shown and two printed retries never share a receipt. An
    option's value that starts with `-` is attached (`--phase=-review`), so the parser reads it as that value.
    09A: a TEMPLATE (a refusal journalled on every tick) may pass `request_id="<request-id>"`, a placeholder the
    owner fills; nothing else replaces the fresh id."""
    held = operands.get("request_id")
    operands = dict(operands, request_id=held if placeholder(held) else fresh_request_id(),
                    instance=instance(operands.get("instance")))
    done = []
    for word in words:
        value = word.format(**operands)
        if value.startswith("-") and word != value and done and done[-1].startswith("--") and "=" not in done[-1]:
            done[-1] += "=" + value
        else:
            done.append(value)
    return done


def own(words, command):
    """The printed line of `command` (an instance's own installed executable, by path) with these exact words."""
    return shlex.join(printed(command, words))


def fresh_request_id():
    """THE ONE fresh `--request-id` a printed retry carries: a new UUID, an ordinary word, so the line runs as shown
    and two printed retries never share a receipt."""
    return str(uuid.uuid4())


_PLACEHOLDER = re.compile(r"<[^<>\s][^<>]*>")


def placeholder(word):
    """Does `word` hold a `<placeholder>` a template names for the operator to replace (`<new-uuid>`,
    `<release>/worker-context`) -- never a value to run with?"""
    return type(word) is str and _PLACEHOLDER.search(word) is not None


def move_exits(command=None, selector=None):
    """DEP-3a (Job 0DY S5; owner rules: no dead ends, commands as data): THE ONE set of exits that moves an instance
    to another release, each command run with COMMAND (a release's executable; default this one's) on the instance
    SELECTOR (default this invocation's): export it whole, convert the dump only when a schema changed, import it.
    Every refusal that names the move carries these, a store opener's included (review r2 #10), so it lives here,
    below every owner."""
    from . import exits

    def run(words):
        return argv(words) if command is None else [str(command), *words]
    export = run(["instance", "export", "--instance", instance(selector), "--output", "<dump>"])
    convert = run(["instance", "convert", "--input", "<dump>", "--output", "<converted>"])
    imported = run(["instance", "import", "--input", "<converted>"])
    return [exits.exit("1. Export", export, "export the stopped instance whole into a new dump directory",
                       fill_of(export)),
            exits.exit("2. Convert", convert, "only when a schema changed: convert the dump to the target release's "
                       "schema versions (otherwise import the dump itself)", fill_of(convert)),
            exits.exit("3. Import", imported, "with the target release, once the old instance is moved aside (the "
                       "import names that move): recreate the instance from the dump", fill_of(imported))]
