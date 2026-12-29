"""Regressions for the repository tooling under `v12/python/tools/`."""


# 06Q (owner rule: no live calls). A fixture once let `account add` reach the
# REAL `codex login --device-auth`, which asked the provider for a device code and
# hung. Modules that can reach a provider login install this guard as their
# `setUpModule`: stand-in `claude` and `codex` that refuse (exit 97) go first on
# PATH for every test in the module, so a missing fake fails in milliseconds
# instead of reaching a provider. A test's own fake CLI still wins where that test
# puts its fake first, as it must.
PROVIDER_CLI_REFUSED = 97


def install_provider_cli_guard():
    """Put refusing stand-ins for `claude` and `codex` first on PATH until the module ends."""
    import os
    import shutil
    import tempfile
    import unittest

    stubs = tempfile.mkdtemp(prefix="no-live-provider-cli-")
    for name in ("claude", "codex"):
        path = os.path.join(stubs, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\necho 'a test reached the real " + name + " CLI; refused (06Q guard)' >&2\n"
                         "exit " + str(PROVIDER_CLI_REFUSED) + "\n")
        os.chmod(path, 0o755)
    before = os.environ.get("PATH", "")
    os.environ["PATH"] = stubs + os.pathsep + before

    def restore():
        os.environ["PATH"] = before
        shutil.rmtree(stubs, ignore_errors=True)

    unittest.addModuleCleanup(restore)


def assert_provider_cli_guarded(case):
    """The guard is in force: each provider CLI on PATH is the refusing stand-in."""
    import shutil
    import subprocess

    for name in ("claude", "codex"):
        found = shutil.which(name)
        case.assertIsNotNone(found, name)
        case.assertIn("no-live-provider-cli-", found)
        case.assertEqual(subprocess.run([found], capture_output=True, timeout=10).returncode, PROVIDER_CLI_REFUSED)


# 0J5 (owner rule: no live provider calls). `provider_checks` reads account identity and allowance from the
# providers' endpoints. Modules that run it install this guard too: urllib refuses every non-loopback host in the
# test process and -- through a `sitecustomize` put first on PYTHONPATH -- in every Python a test starts (a
# subprocess run, `just provider-checks`). A test's own injected opener never reaches urllib, as it must.
NETWORK_REFUSED = "refused by the test network guard (no live provider calls)"
_NETWORK_GUARD = '''import urllib.error, urllib.parse, urllib.request
_open = urllib.request.OpenerDirector.open
def _guarded(self, fullurl, *args, **kwargs):
    url = fullurl if isinstance(fullurl, str) else fullurl.full_url
    if urllib.parse.urlsplit(url).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise urllib.error.URLError(%r)
    return _open(self, fullurl, *args, **kwargs)
urllib.request.OpenerDirector.open = _guarded
''' % NETWORK_REFUSED


def install_provider_network_guard():
    """Refuse every non-loopback urllib request, here and in child Pythons, until the module ends."""
    import os
    import shutil
    import tempfile
    import unittest
    import urllib.request

    guard = tempfile.mkdtemp(prefix="no-live-provider-network-")
    with open(os.path.join(guard, "sitecustomize.py"), "w", encoding="utf-8") as handle:
        handle.write(_NETWORK_GUARD)
    before_path, before_open = os.environ.get("PYTHONPATH"), urllib.request.OpenerDirector.open
    os.environ["PYTHONPATH"] = guard + (os.pathsep + before_path if before_path else "")
    exec(compile(_NETWORK_GUARD, os.path.join(guard, "sitecustomize.py"), "exec"), {})

    def restore():
        urllib.request.OpenerDirector.open = before_open
        if before_path is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = before_path
        shutil.rmtree(guard, ignore_errors=True)

    unittest.addModuleCleanup(restore)


def assert_provider_network_guarded(case):
    """The guard is in force here and in a child Python: a provider endpoint is refused before any connection."""
    import subprocess
    import sys
    import urllib.error
    import urllib.request

    probe = "import urllib.request\ntry:\n urllib.request.urlopen('https://api.anthropic.com/api/oauth/usage', timeout=1)\nexcept Exception as e:\n print(e)"
    with case.assertRaises(urllib.error.URLError) as caught:
        urllib.request.urlopen("https://chatgpt.com/backend-api/wham/usage", timeout=1)
    case.assertIn(NETWORK_REFUSED, str(caught.exception))
    case.assertIn(NETWORK_REFUSED, subprocess.run([sys.executable, "-B", "-c", probe], capture_output=True, text=True, timeout=30).stdout)


def fixture_jwt(claims):
    """A fixture (never live) JWT carrying `claims`: unsigned, header `{"alg": "none"}`. THE one test encoder."""
    import base64
    import json

    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'none'})}.{part(claims)}.fixture-signature"


def _fixture_answer():
    import io

    class FixtureAnswer(io.BytesIO):
        """A fake HTTP response body for an injected opener: a context manager closed on exit."""
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()
    return FixtureAnswer


FixtureAnswer = _fixture_answer()


def justfile_dump(justfile):
    """`just --dump --dump-format json` of one justfile: its recipes, settings, modules and assignments, parsed."""
    import json
    import shutil
    import subprocess

    return json.loads(subprocess.run([shutil.which("just") or "just", "--justfile", str(justfile), "--dump", "--dump-format",
                                      "json"], capture_output=True, text=True, check=True, timeout=60).stdout)
