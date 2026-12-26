"""THE ONE exit facility (08I, 07O F5): the commands a refusal carries as data.

05L-D round 3 (owner ruling: COMMANDS AS DATA). An owner command is never
extracted from prose. A refusal that names commands carries them as `exits`:
`[{"label", "command", "text"}]`, where `command` is one ARGV (a list of exact
words, or None when no command can be given) and `text` is prose with no
command in it. Readers print each command verbatim on its own line and never
cut it; nothing reads a command back out of a message.

Round 4: A TEMPLATE SAYS IT IS ONE. A command the owner must complete first (a
reason only they have) carries `fill`: the placeholder words of its argv.
Readers print it under a template label that names those words, never under
the label that says a line runs exactly as shown.

Every exit is built by `exit` and every holder gets its exits by `attach` (or
`refusal`), each a fresh copy in the one shape;
`tests.manager.test_source_boundary` scans for exit dicts and `.exits =`
written anywhere else. Standard library only, with nothing imported at module
level: `tools.instance_name` loads this file under the ambient `python3`.
"""


def exit(label, command, text, fill=None):
    """One exit: its label, its command as an argv (or None), what it does in prose, and `fill` for a template."""
    one = {"label": label, "command": None if command is None else [str(word) for word in command], "text": text}
    if fill:
        one["fill"] = [str(word) for word in fill]
    return one


def _copy(one):
    if type(one["command"]) is str:  # a whole line an older owner journalled (a credential hold's): kept, never split
        return dict(_copy(dict(one, command=None)), command=one["command"])
    return exit(one["label"], one["command"], one["text"], one.get("fill"))


def attach(holder, exits):
    """`holder` (a refusal, or any object that says a remedy), carrying a fresh copy of `exits` as its member."""
    holder.exits = [_copy(one) for one in exits]
    return holder


def refusal(category, code, message, exits):
    """A refusal carrying its commands as data (`exits`); the prose is whatever the caller wrote."""
    from .contracts import ContractRefusal
    return attach(ContractRefusal(category, code, message), exits)


def carried(error):
    """The exits list ERROR carries, not copied: its own `exits` member, else (R144, owner rule 2026-12-21: every
    place that shows a refusal prints its exit commands) the nearest error of its cause/context chain that carries
    one, so a refusal re-raised with new words keeps the commands of the one it replaced. [] when none does; an own
    empty list says none deliberately and ends the walk."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        held = getattr(error, "exits", None)
        if type(held) is list:
            return held
        error = error.__cause__ or error.__context__
    return []


def exits_of(error):
    """The exits an error carries as data (`carried`), each a fresh copy; [] when it carries none."""
    return [_copy(one) for one in carried(error) if type(one) is dict]


def shaped(held):
    """THE ONE shape-checked reader of a held list of exits (a refusal's member, a record's `failure.exits`, a status
    document's): each a fresh copy in the one shape, or [] when it is not a list of well-formed exits."""
    if type(held) is not list:
        return []
    found = []
    for one in held:
        if type(one) is not dict or type(one.get("label")) is not str or type(one.get("text")) is not str:
            return []
        command = one.get("command")
        if command is not None and (type(command) is not list or not command or any(type(word) is not str for word in command)):
            return []
        fill = one.get("fill")
        if fill is not None and (type(fill) is not list or any(type(word) is not str for word in fill)):
            return []
        found.append(exit(one["label"], command, one["text"], fill))
    return found


def lines(held, prose=None):
    """08Z (owner rule 2026-12-21; copilot 2026-12-25: ONE path): THE printed lines of a refusal's or decision's exits,
    whichever view shows them -- the manager's log, every CLI refusal and batch report, status, `job status`, `job
    decisions`. HELD is a holder carrying exits (`carried`) or a list of exits in the one shape (`label`, `text`,
    `command` an argv or a whole printed line, `fill`). Per exit, labelled or not: its prose on one bounded line
    (`prose(one)`, default `label: text`), then -- when it names a command -- that command whole on its own line under
    its template warning when it has words to fill, else as a line that runs exactly as shown; a command that is not
    one printable line is withheld and said to be. Nothing is filtered: every exit is printed."""
    from . import command_line
    said = []
    for one in held if type(held) is list else carried(held):
        if type(one) is not dict:
            continue
        said.append(command_line.one_line(prose(one) if prose else str(one.get("label")) + ": " + str(one.get("text"))))
        if one.get("command"):
            shown = command_line.command_text(one["command"])
            fill = one.get("fill")
            said.append(command_line.WITHHELD_COMMAND if shown is None
                        else command_line.command_fact(shown, fill if type(fill) is list and fill else None))
    return said
