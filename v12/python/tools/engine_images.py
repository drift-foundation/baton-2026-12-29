"""Job 04P: the engine test images and workspace group a full run needs, from this checkout.

`just test-all` (and so `just release`) needs two images and one group that used
to exist only on the owner's host:

  BATON_W32577_IMAGE_DIGEST     the reference worker, `worker/Dockerfile`
  BATON_V12_PRIVATE_LINE_IMAGE  the initial-access image,
                                `tests/fixtures/engine-images/Dockerfile.private-line`
  BATON_V12_WORKSPACE_GROUP     a dedicated group this account holds
  BATON_V12_INITIAL_ACCESS_ENGINE=1

`just engine-images [GROUP]` checks the group FIRST (no engine call, so a missing
group costs nothing), then builds both recipes with the one reproducible build,
`tools.worker_image.build_worker_image` (pinned base, `--no-cache`, build clock and
receipts normalized out). It prints the `export` lines on stdout -- nothing else goes
there -- and writes the same lines to `env_file`, the prepared environment's default state
directory (`tools.environment.venv_path`), OUTSIDE the checkout: `just release` refuses a dirty
checkout, so a file the operator was told to write inside it would stop the release.
Progress goes to stderr.

`--check` is `just test-all`'s up-front refusal: the four variables are set, or it
refuses carrying, as argv exits, the file to source (when this login wrote it) and the recipe.

Baton never creates or changes a host group: a missing one is refused with the
commands that create it, carried as argv exits (`baton_v12.exits`). The image builds
themselves are an engine gate; what is held without a daemon is this composition
(`tests.tools.test_release.TheEngineImages*`).
"""
import argparse
import os
import pathlib
import subprocess
import sys

from tools import worker_image

HERE = pathlib.Path(__file__).resolve().parents[1]          # v12/python
WORKER = HERE.parent / "worker"
FIXTURE = HERE / "tests" / "fixtures" / "engine-images"
REPOSITORY = "baton-v12-engine-test"
DEFAULT_GROUP = "baton-workspace"
# (variable, tag, build context, recipe), in the order they are built and printed.
IMAGES = (("BATON_W32577_IMAGE_DIGEST", REPOSITORY + ":reference-worker", WORKER, WORKER / "Dockerfile"),
          ("BATON_V12_PRIVATE_LINE_IMAGE", REPOSITORY + ":private-line", FIXTURE, FIXTURE / "Dockerfile.private-line"))
ACCESS = "BATON_V12_INITIAL_ACCESS_ENGINE"
GROUP = "BATON_V12_WORKSPACE_GROUP"


class EngineImagesRefusal(Exception):
    pass


def env_file(environ=None):
    """Where the lines are written: the default state directory of the prepared environment
    (`environment.venv_path` with no BATON_V12_VENV override, so a checkout-local venv never puts it in the checkout)."""
    from tools import environment
    environ = dict(os.environ if environ is None else environ)
    environ.pop(environment.VENV_ENV, None)
    return environment.venv_path(environ).parent / "baton-v12-engine-images.env"


def _recipe_exit(label, words, text):
    """THE argv exit of a source recipe (`instance_name.recipe_argv`: the v12 justfile by absolute path); its
    `<placeholder>` words are the template's fill. Every recipe command this tool prints is made here (07Z: the words
    are this module's own, never what the operator typed)."""
    from baton_v12 import command_line, exits
    from tools import instance_name
    return exits.exit(label, instance_name.recipe_argv(words), text, command_line.fill_of(words))


def _rerun(group):
    """The recipe's fixed form: `engine-images`, or the template `engine-images <group>` when another was named."""
    words = ["engine-images"] if str(group) == DEFAULT_GROUP else ["engine-images", "<group>"]
    return _recipe_exit("rerun", words, "build the engine test images and write the lines")


def _source(place):
    from baton_v12 import exits
    return exits.exit("source", [".", str(place)], "set the four lines in this shell (a fresh shell needs it again)")


def workspace_group(value):
    """The gid of the dedicated group VALUE names, held by this process; else a refusal carrying the fix as exits.

    Shape, gid 0 and the primary group: `pool_apply.workspace_group`, the
    installed pool's own check. Held: the manager's own `check_workspace_group`.
    The host commands are `pool_apply.workspace_group_exits`, shared with the pool.
    """
    import grp
    from baton_v12 import exits
    from tools import pool_apply
    rerun = _rerun(value)
    try:
        gid = pool_apply.workspace_group(value, name_it="then rerun this recipe", then=[rerun])
    except pool_apply.PoolRefusal as refusal:
        raise exits.attach(EngineImagesRefusal(str(refusal).replace(" Nothing was changed.", "")),
                           exits.exits_of(refusal)) from refusal
    from baton_v12.contracts import ContractRefusal
    from baton_v12.worker_manager import workspaces
    try:
        workspaces.check_workspace_group(gid, what="workspace group " + str(value))
    except ContractRefusal as refusal:
        try:
            name, create = grp.getgrgid(gid).gr_name, False
        except KeyError:
            # No group has this gid: join the default group when it exists, create it only when it does not.
            try:
                name, create = grp.getgrnam(DEFAULT_GROUP).gr_name, False
            except KeyError:
                name, create = DEFAULT_GROUP, True
        raise exits.attach(EngineImagesRefusal(
            "this login does not hold workspace group " + str(value) + " (gid " + str(gid) + "); run the commands "
            "below, then rerun this recipe"), pool_apply.workspace_group_exits(name, create=create, then=[rerun])) from refusal
    return gid


NAMES = tuple(variable for variable, *_ in IMAGES) + (ACCESS, GROUP)


def environment_argv(digests, gid):
    """The four `export` commands, as argv, in a fixed order; their printed lines are `environment_lines`."""
    values = [digests[variable] for variable, *_ in IMAGES] + ["1", str(gid)]
    return [["export", name + "=" + value] for name, value in zip(NAMES, values)]


def environment_lines(digests, gid):
    """The exact lines `just test-all` and `just release` need, rendered by the one argv renderer exits use."""
    from baton_v12 import command_line
    return [command_line.command_text(argv) for argv in environment_argv(digests, gid)]


def _ours(place):
    """PLACE is a regular file of this login that nobody else may write (review r2: never offer to source a file in
    a shared directory that another account could have put there)."""
    import stat
    try:
        held = os.lstat(place)
    except OSError:
        return False
    return stat.S_ISREG(held.st_mode) and held.st_uid == os.getuid() and not held.st_mode & 0o022


def check(environ=None):
    """`just test-all`'s up-front refusal: None when all four lines are in the environment, else the refusal."""
    from baton_v12 import exits
    environ = os.environ if environ is None else environ
    missing = [name for name in NAMES if not environ.get(name)]
    if not missing:
        return None
    place = env_file(environ)
    said = ", ".join(missing) + (" is" if len(missing) == 1 else " are") + " not set; "
    if _ours(place):
        return exits.attach(EngineImagesRefusal(said + "source the lines the engine-images recipe wrote, or rebuild them, "
                                                "then rerun"), [_source(place), _rerun(DEFAULT_GROUP)])
    return exits.attach(EngineImagesRefusal(said + "build the engine test images and name the workspace group (for "
                                            "another group, the template), source the file it writes, then rerun"),
                        [_rerun(DEFAULT_GROUP), _rerun("<group>"), _source(place)])


def _write(place, lines):
    """The lines at PLACE, atomically and durably (`baton_v12.durable`, the one file replacer)."""
    from baton_v12 import durable
    place.parent.mkdir(parents=True, exist_ok=True)
    durable.replace(place, "".join(line + "\n" for line in lines).encode(), mode=0o600, exact_mode=0o600)


def release_exit(text="certify the release (it runs the full suite)", retest=False):
    """The `release` recipe as an argv exit, `--retest` kept when asked (0D8: also `just release`'s own up-front refusal,
    `release.certify`, whose retry repeats the retest the operator asked for)."""
    return _recipe_exit("release", ["release", *(["--retest"] if retest else [])], text)


def next_steps(place):
    """What to run with the written lines, as exits: source them, then the full run or the release."""
    return [_source(place),
            _recipe_exit("test", ["test-all", "<absolute-log>"], "the full suite with the engine gates"),
            release_exit()]


def _refused(refusal, stderr):
    from tools import command_errors
    print("refused: " + str(refusal), file=stderr)
    command_errors.print_exits(refusal, stderr)
    return 2


def build(engine="docker", *, builder=None, stream=sys.stderr):
    """{variable: image ID} of every recipe in IMAGES, each built by the one reproducible build."""
    platform = worker_image.engine_platform(engine)
    digests = {}
    for variable, tag, context, recipe in IMAGES:
        base = worker_image.ensure_base(engine, recipe)
        print(f"building {tag} from {recipe} on {base} for {platform}", file=stream)
        digests[variable] = (builder or worker_image.build_worker_image)(engine, context, recipe, tag, platform)
        print(f"built    {tag} {digests[variable]}", file=stream)
    return digests


def main(argv=None, *, stdout=sys.stdout, stderr=sys.stderr, builder=None, environ=None):
    parser = argparse.ArgumentParser(prog="engine_images", allow_abbrev=False,
                                     description="Build the engine test images and print the test-all environment.")
    parser.add_argument("--group", default=DEFAULT_GROUP, help="the dedicated workspace group, by name or id")
    parser.add_argument("--engine", default="docker")
    parser.add_argument("--check", action="store_true", help="refuse unless the four lines are in the environment")
    taken = parser.parse_args(argv)
    if taken.check:
        refusal = check(environ)
        return 0 if refusal is None else _refused(refusal, stderr)
    try:
        gid = workspace_group(taken.group)
        digests = build(taken.engine, builder=builder, stream=stderr)
    except EngineImagesRefusal as refusal:
        return _refused(refusal, stderr)
    except (AssertionError, OSError, subprocess.SubprocessError) as failure:
        # The builder's cleanup evidence travels as exception notes (`worker_image.build_worker_image`); kept.
        from tools import command_errors
        said = "; ".join([str(failure)[:2000], *getattr(failure, "__notes__", ())])
        print("error: the engine image build failed: " + said + "; fix it and rerun", file=stderr)
        for line in command_errors.exit_lines([_rerun(taken.group)]):
            print(line, file=stderr)
        return 1
    from tools import command_errors
    lines = environment_lines(digests, gid)
    place = env_file(environ)
    _write(place, lines)
    for line in lines:
        print(line, file=stdout)
    print("wrote these lines to " + str(place), file=stderr)
    for line in command_errors.exit_lines(next_steps(place)):
        print(line, file=stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
