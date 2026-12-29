"""`job export` and `job load`: retired (Job 0DY S5; owner ruling Q8, 2026-12-26; DESIGN DEP-3a).

An instance moves between releases whole: `instance export`, `instance convert` (only when a schema changed) and
`instance import`. The two verbs stay only to refuse, each with those three commands as exits (`command_line.move_exits`),
so a script or habit that still types them reaches the move instead of an unknown verb.
"""
from tools import command_errors


class MovedRefusal(command_errors.CommandRefusal):
    pass


def refusal(verb):
    """The refusal of the retired `job VERB`, its exits the move (`command_line.move_exits`) on this invocation's instance."""
    from baton_v12 import exits
    from baton_v12.command_line import move_exits
    return exits.attach(MovedRefusal(
        "`job " + verb + "` is retired: an instance moves to another release whole, with every Job, Run, thread, "
        "evidence record and configuration, by `instance export`, `instance convert` (only when a schema changed) "
        "and `instance import` (INSTALL.md, \"Move to a later release\"). Nothing was read or written."),
        move_exits())


# The options each retired verb took (12.14.13's parsers), accepted only so an old command line reaches the refusal;
# nothing reads them. A flag is (option, True).
OPERANDS = {"export": (("--instance", False), ("--output", False)),
            "load": (("--instance", False), ("--input", False), ("--request-id", False), ("--template", False),
                     ("--project", False), ("--json", True))}


def main(argv, *, verb, prog=None, stream=None):
    """The installed entry of the retired `job export` (`verb` export) and `job load` (`verb` load): refuses. Its parser
    takes the verb's old operands, so `--help` says it is retired and an unknown option is the ordinary usage error."""
    parser = command_errors.ArgumentParser(prog=prog or "job " + verb, description="Retired (Job 0DY S5): refuses, "
                                           "naming `instance export`, `instance convert` and `instance import`.")
    for option, flag in OPERANDS[verb]:
        parser.add_argument(option, help="accepted and ignored: the command refuses", **({"action": "store_true"} if flag else {}))
    parser.parse_args(argv)
    raise refusal(verb)
