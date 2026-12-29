# The repository root forwards to v12/justfile (0H8, owner 2026-12-27). Each recipe below is one v12/justfile has,
# run from where it was typed.

# List the v12 recipes.
default:
    cd {{quote(invocation_directory())}} && just --justfile {{quote(justfile_directory() / "v12" / "justfile")}} default

# Check provider accounts (v12/docs/PROVIDER-CHECKS.md).
[positional-arguments]
provider-checks *ARGS:
    cd {{quote(invocation_directory())}} && just --justfile {{quote(justfile_directory() / "v12" / "justfile")}} provider-checks "$@"

# Start the v12 stack (v12/docs/STACK.md).
[positional-arguments]
start *ARGS:
    cd {{quote(invocation_directory())}} && just --justfile {{quote(justfile_directory() / "v12" / "justfile")}} start "$@"

# Stop the v12 stack.
[positional-arguments]
stop *ARGS:
    cd {{quote(invocation_directory())}} && just --justfile {{quote(justfile_directory() / "v12" / "justfile")}} stop "$@"

# Show the v12 stack status.
[positional-arguments]
status *ARGS:
    cd {{quote(invocation_directory())}} && just --justfile {{quote(justfile_directory() / "v12" / "justfile")}} status "$@"

# Retired (061, owner 2026-12-15): v12 instances are named by project; the refusal names the commands.
[positional-arguments]
promote *ARGS:
    cd {{quote(invocation_directory())}} && just --justfile {{quote(justfile_directory() / "v12" / "justfile")}} promote "$@"
