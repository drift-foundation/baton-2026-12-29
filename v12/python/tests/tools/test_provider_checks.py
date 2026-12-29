"""Fake CLI checks only: never contacts a provider or reads real auth files."""
import importlib.util
import json
import shlex
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('provider_checks', ROOT / 'tools/provider_checks.py')
checks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checks)
FAKE = r'''
import argparse,json,os,sys,time,signal
from pathlib import Path
provider=Path(sys.argv[0]).name
home=os.environ.get('CODEX_HOME' if provider=='codex' else 'CLAUDE_CONFIG_DIR')
mode=Path(home).name
phase='usage' if sys.argv[1]=='app-server' else 'login' if sys.argv[1] in ('login','auth') else 'live'
# Model the documented optional positional prompt and greedy <configs...>.
# argparse owns the parsing: the fake does not just look for a sentinel flag.
if provider=='claude' and phase=='live':
 parser=argparse.ArgumentParser()
 parser.add_argument('--print',action='store_true')
 parser.add_argument('--verbose',action='store_true')
 parser.add_argument('--output-format')
 parser.add_argument('--no-session-persistence',action='store_true')
 parser.add_argument('--tools',nargs='+')
 parser.add_argument('--disable-slash-commands',action='store_true')
 parser.add_argument('--setting-sources')
 parser.add_argument('--settings')
 parser.add_argument('--strict-mcp-config',action='store_true')
 parser.add_argument('--mcp-config',nargs='+')
 parser.add_argument('prompt',nargs='?')
 parsed=parser.parse_args(sys.argv[1:])
 try:
  for value in parsed.mcp_config:
   if json.loads(value)!={'mcpServers':{}}:raise ValueError()
 except (ValueError,TypeError):
  print('Error: Invalid MCP configuration: private-path DO-NOT-PRINT',file=sys.stderr)
  sys.exit(1)
 if not parsed.prompt:
  print('error: missing required argument prompt',file=sys.stderr);sys.exit(1)
with open(os.environ['CHECK_RECORD'],'a') as f:
 f.write(json.dumps({'provider':provider,'home':home,'phase':phase,'argv':sys.argv[1:],
 'overrides':{k:os.environ[k] for k in ('OPENAI_API_KEY','ANTHROPIC_API_KEY','CLAUDE_CODE_OAUTH_TOKEN','OPENAI_BASE_URL') if k in os.environ},'cwd':os.getcwd()})+'\n')
if mode in ('hang','interrupt'):
 signal.signal(signal.SIGTERM,signal.SIG_IGN)
 pid=os.fork()
 if pid==0:
  while True: time.sleep(1)
 Path(os.environ['CHILD_PID']).write_text(str(pid))
 while True: time.sleep(1)
if phase=='usage':
 assert sys.argv[1:]==['app-server','--listen','stdio://']
 first=json.loads(sys.stdin.readline())
 assert first['id']==1 and first['method']=='initialize'
 assert first['params']['clientInfo']['name']=='baton_provider_checks'
 print(json.dumps({'method':'account/rateLimits/updated','params':{'DO-NOT-PRINT':True}}),flush=True)
 print(json.dumps({'id':99,'result':{}}),flush=True)
 print(json.dumps({'id':1,'result':{}}),flush=True)
 assert json.loads(sys.stdin.readline())['method']=='initialized'
 assert json.loads(sys.stdin.readline())=={'id':2,'method':'account/rateLimits/read'}
 if mode=='rpc-error':print(json.dumps({'id':2,'error':{'message':'DO-NOT-PRINT'}}),flush=True)
 elif mode=='rpc-malformed':print('DO-NOT-PRINT',flush=True)
 elif mode=='rpc-overflow':print('x'*1100000,flush=True)
 elif mode=='rpc-exit':sys.exit(0)
 elif mode=='rpc-features':
  now=int(time.time())
  print(json.dumps({'id':2,'result':{'rateLimitsByLimitId':{
   'codex':{'limitId':'codex','primary':{'usedPercent':20,'windowDurationMins':10080,'resetsAt':now+86400+30}},
   'codex_bengalfox':{'limitId':'codex_bengalfox','limitName':'GPT-5.3-Codex-Spark','primary':{'usedPercent':50,'windowDurationMins':300,'resetsAt':now+3600+30}},
   'feature_a':{'limitId':'feature_a','limitName':'Shared','primary':{'usedPercent':10,'windowDurationMins':300,'resetsAt':now+3600+30}},
   'feature_b':{'limitId':'feature_b','limitName':'Shared','primary':{'usedPercent':30,'windowDurationMins':300,'resetsAt':now+3600+30}},
   'bad\nid':{'primary':{'usedPercent':1,'windowDurationMins':300,'resetsAt':now+3600+30}},
   'credits':{'balance':'DO-NOT-PRINT'}}}}),flush=True)
 elif mode=='rpc-timeout':
  signal.signal(signal.SIGTERM,signal.SIG_IGN)
  pid=os.fork()
  if pid==0:
   while True:time.sleep(1)
  Path(os.environ['CHILD_PID']).write_text(str(pid))
 else:
  print(json.dumps({'id':2,'result':{'rateLimitsByLimitId':{'codex':{
   'primary':{'usedPercent':20,'windowDurationMins':10080,'resetsAt':2000000000},
   'secondary':{'usedPercent':75.5,'windowDurationMins':300,'resetsAt':2000000000},
   'credits':{'balance':'DO-NOT-PRINT'}}}}}),flush=True)
 while True:time.sleep(1)
if phase=='login':
 if provider=='codex':
  print('Not logged in' if mode=='auth' else 'Logged in using ChatGPT',file=sys.stderr)
  sys.exit(1 if mode=='auth' else 0)
 print(json.dumps({'loggedIn':mode!='auth','secret':'DO-NOT-PRINT'}));sys.exit(0)
if mode=='quota':
 print(json.dumps({'type':'error','message':'usage limit reached DO-NOT-PRINT'}));sys.exit(1)
if mode=='auth':
 print('authentication failed DO-NOT-PRINT',file=sys.stderr);sys.exit(1)
if mode=='malformed':print('DO-NOT-PRINT');sys.exit(0)
if mode=='overflow':print('x'*1100000);sys.exit(0)
if provider=='claude':
 assert parsed.output_format=='stream-json' and parsed.verbose
 print(json.dumps({'type':'system','subtype':'init','session_id':mode}))
 if mode=='models-stream':
  now=int(time.time())
  print(json.dumps({'type':'rate_limit_event','session_id':mode,'rate_limit_info':{'status':'allowed','unifiedWindows':{
   'five_hour':{'utilization':.25,'resetsAt':now+3600+30},'seven_day':{'utilization':.5,'resetsAt':now+86400+30},
   'seven_day_opus':{'utilization':.1,'resetsAt':now+2*86400+30},'overage':{'utilization':.9,'resetsAt':now+60}}}}))
 if mode=='quota-stream':
  print(json.dumps({'type':'rate_limit_event','session_id':mode,'rate_limit_info':{'rateLimitType':'five_hour','utilization':.13,'resetsAt':2000000000,'status':'allowed'}}))
 print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'Pong! Ready.','session_id':mode}))
else:
 print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Pong! Ready.'}}))
 print(json.dumps({'type':'turn.completed','usage':{}}))
'''


from tests.tools import (assert_provider_cli_guarded, assert_provider_network_guarded, fixture_jwt, FixtureAnswer,  # noqa: E402
                         install_provider_cli_guard, install_provider_network_guard)


def setUpModule():
    install_provider_cli_guard()      # 06Q
    install_provider_network_guard()  # 0J5


class NoLiveProviderCli(unittest.TestCase):
    def test_every_test_here_runs_behind_refusing_provider_cli_stand_ins(self):
        """06Q: no test in this module can reach a real `claude` or `codex` login."""
        assert_provider_cli_guarded(self)

    def test_no_test_here_or_python_it_starts_can_reach_a_provider_endpoint(self):
        """0J5: identity and allowance are read from provider endpoints; here urllib refuses them, in children too."""
        assert_provider_network_guarded(self)


def run_main(case, opener, *argv, env=None):
    """THE in-process run of the tool for every case here: `main` with the injected opener, `env` (when given) as the
    whole environment; nothing logged and no fixture secret in stdout or stderr. (code, stdout, stderr)."""
    import contextlib, io
    out, err = io.StringIO(), io.StringIO()
    with patch.dict(os.environ, env or {}, clear=env is not None), case.assertNoLogs(level='DEBUG'), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = checks.main(['--timeout', '2', *argv], opener=opener)
    for secret in SECRETS + ('DO-NOT-PRINT',):
        case.assertNotIn(secret, out.getvalue() + err.getvalue())
    return code, out.getvalue(), err.getvalue()


class ProviderChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='provider-check-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        for provider in ('codex', 'claude'):
            p = self.bin / provider
            p.write_text('#!' + sys.executable + '\n' + FAKE)
            p.chmod(0o700)
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ['PATH'],
                        HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / 'configuration'), XDG_RUNTIME_DIR=str(self.root),
                        CHECK_RECORD=str(self.root / 'calls'), CHILD_PID=str(self.root / 'child'),
                        CODEX_HOME='/must-not-inherit', CLAUDE_CONFIG_DIR='/must-not-inherit',
                        OPENAI_API_KEY='DO-NOT-PRINT', ANTHROPIC_API_KEY='DO-NOT-PRINT',
                        CLAUDE_CODE_OAUTH_TOKEN='DO-NOT-PRINT', OPENAI_BASE_URL='https://wrong.invalid')
        self.env.pop('PROVIDER_CHECKS_CONFIG', None)
        # Job 049: a developer shell's selectors must never point a case at a
        # real broker root, instance registry or instances tree.
        for name in ('BATON_BROKER_ROOT', 'BATON_INSTANCES_ROOT', 'BATON_INSTANCE', 'BATON_CREDENTIAL_SOURCES'):
            self.env.pop(name, None)

    def config(self, entries):
        accounts=[]
        for provider, mode in entries:
            home=self.root / 'homes with spaces' / mode
            home.mkdir(parents=True,exist_ok=True)
            accounts.append({'provider':provider,'label':provider+' '+mode,'home':str(home),'mode':'live'})
        path=self.root / 'config with spaces $(false).json'
        path.write_text(json.dumps({'accounts':accounts}))
        return path

    def invoke(self, path=None, timeout='2', command=None):
        # 0JD: these cases read each account's block (`--details`); the default tables have their own cases.
        argv=command or [sys.executable,'-B',str(ROOT/'tools/provider_checks.py'),'--details','--timeout',timeout]
        if path:argv += ['--config',str(path)]
        return subprocess.run(argv,env=self.env,cwd=ROOT,capture_output=True,text=True,timeout=10)

    def calls(self):
        return [json.loads(line) for line in (self.root/'calls').read_text().splitlines()]

    def test_a_quoted_tilde_is_taken_literally_and_the_printed_retry_runs_as_printed(self):
        """06I (owner): `~` is the shell's job. A quoted `~` in --config, PROVIDER_CHECKS_CONFIG or BATON_BROKER_ROOT is
        a directory called `~` where the command ran -- never HOME, even when HOME holds one. The printed retry is
        the run that works: it drops the configuration it is fixing (an inherited PROVIDER_CHECKS_CONFIG included),
        keeps the options given, and is RUN here AS PRINTED, in the same environment, to exit 0."""
        (self.root / 'brk' / 'claude-home').mkdir(parents=True)
        (self.root / 'cfg.json').write_text(json.dumps({'accounts': []}))
        self.broker('claude-main', ('.credentials.json',))          # Baton's default root holds a healthy source
        typed = self.root / 'typed'
        typed.mkdir()
        tool = str((ROOT / 'tools/provider_checks.py').resolve())
        default = str(self.root / '.config' / 'baton' / 'broker')
        shadow = self.root / 'interpreter'
        shadow.mkdir()
        (shadow / 'python3').symlink_to(sys.executable)          # `python3` as printed is this interpreter
        environ = dict(self.env, PATH=str(shadow) + os.pathsep + self.env['PATH'])
        for argv, env, said, fixed in (
                (['--config', '~/cfg.json'], {}, 'Configuration unavailable or invalid: ' + str(typed / '~' / 'cfg.json'),
                 ['env', '-u', 'PROVIDER_CHECKS_CONFIG', 'python3', tool, '--timeout', '7']),
                ([], {'PROVIDER_CHECKS_CONFIG': '~/cfg.json'}, 'Configuration unavailable or invalid: ' + str(typed / '~' / 'cfg.json'),
                 ['env', '-u', 'PROVIDER_CHECKS_CONFIG', 'python3', tool, '--timeout', '7']),
                ([], {'BATON_BROKER_ROOT': '~/brk'}, 'no broker sources under ' + str(typed / '~' / 'brk'),
                 ['env', '-u', 'PROVIDER_CHECKS_CONFIG', 'BATON_BROKER_ROOT=' + default, 'python3', tool, '--timeout', '7'])):
            with self.subTest(argv=argv, env=env):
                result = subprocess.run([sys.executable, '-B', tool, '--timeout', '7'] + argv, env=dict(environ, **env),
                                        cwd=typed, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(said, result.stderr)
                self.assertIn('a quoted ~ is taken literally', result.stderr)
                self.assertNotIn('claude-home', result.stdout + result.stderr)
                printed = result.stderr.split('Fix', 1)[1].split(': ', 1)[1].splitlines()[0]
                self.assertEqual(shlex.split(printed), fixed)
                ran = subprocess.run(['bash', '-c', printed], env=dict(environ, **env), cwd='/', capture_output=True,
                                     text=True, timeout=30)
                self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
                self.assertIn('CLAUDE\nLOGIN        ACCOUNT\nclaude-main  -        undetermined\n', ran.stdout)
                self.assertNotIn('discovered', ran.stdout)

    def test_with_nothing_to_check_yet_the_retry_creates_the_first_source_first(self):
        """06I (owner): a printed retry is built only from what works. With no default configuration and no broker
        source to fall back on, the refusal prints the one step that creates a source -- the root and one account
        directory, logged in by broker_accounts -- then the same run; RUN here AS PRINTED (a fake provider login
        installs a fixture document), it exits 0."""
        from tests.tools import test_broker_accounts as fixtures
        tool = str((ROOT / 'tools/provider_checks.py').resolve())
        shadow = self.root / 'login-bin'
        shadow.mkdir()
        (shadow / 'python3').symlink_to(sys.executable)
        (shadow / 'claude').write_text(fixtures.FAKE_CLI)
        (shadow / 'claude').chmod(0o755)
        document = self.root / 'new-login.json'
        document.write_text(json.dumps(fixtures.claude_doc(4102444800)))
        environ = dict(self.env, PATH=str(shadow) + os.pathsep + self.env['PATH'], VAR='CLAUDE_CONFIG_DIR',
                       FILE='.credentials.json', NEWDOC=str(document), LOG=str(self.root / 'login.log'))
        default = self.root / '.config' / 'baton' / 'broker'
        for argv, env, label in ((['--config', str(self.root / 'absent.json')], {}, 'Fix: '),
                                 ([], {'BATON_BROKER_ROOT': '~/brk'}, 'Fix (the default root, by full path): '),
                                 ([], {}, 'Fix: ')):
            with self.subTest(argv=argv, env=env):
                if default.exists():
                    __import__('shutil').rmtree(self.root / '.config')
                result = subprocess.run([sys.executable, '-B', tool, '--timeout', '7'] + argv, env=dict(environ, **env),
                                        cwd=self.root, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                printed = result.stderr.split(label, 1)[1].splitlines()[0]
                steps = [shlex.split(step) for step in printed.split(' && ')]
                self.assertEqual(steps[0], ['mkdir', '-p', '-m', '700', str(default)])
                self.assertEqual(steps[1], ['mkdir', '-m', '700', str(default / 'claude-main')])
                self.assertEqual(steps[2][-2:], ['login', 'claude-main'])
                self.assertEqual(steps[3][:3], ['env', '-u', 'PROVIDER_CHECKS_CONFIG'])
                ran = subprocess.run(['bash', '-c', printed], env=dict(environ, **env), cwd='/', capture_output=True,
                                     text=True, timeout=60)
                self.assertEqual(ran.returncode, 0, printed + '\n' + ran.stdout + ran.stderr)
                # 0JD: by default the report is the tables (where the sources came from is under --details).
                self.assertIn('CLAUDE\nLOGIN        ACCOUNT\nclaude-main  -        undetermined\n', ran.stdout)
                self.assertNotIn('discovered', ran.stdout)

    def test_an_invalid_default_configuration_is_set_aside_by_the_retry_never_reloaded(self):
        """06I review r3 (A3): the retry for a refused configuration runs without it; when the DEFAULT configuration is
        the invalid one -- selected explicitly with --config or PROVIDER_CHECKS_CONFIG, or found by default -- that run
        would load it again, so the retry first sets it aside under a new name (never deleted), then runs on the broker
        sources (created first when there are none). RUN AS PRINTED, each exits 0; the invalid file is kept beside."""
        from tests.tools import test_broker_accounts as fixtures
        tool = str((ROOT / 'tools/provider_checks.py').resolve())
        shadow = self.root / 'login-bin'
        shadow.mkdir()
        (shadow / 'python3').symlink_to(sys.executable)
        (shadow / 'claude').write_text(fixtures.FAKE_CLI)
        (shadow / 'claude').chmod(0o755)
        document = self.root / 'new-login.json'
        document.write_text(json.dumps(fixtures.claude_doc(4102444800)))
        environ = dict(self.env, PATH=str(shadow) + os.pathsep + self.env['PATH'], VAR='CLAUDE_CONFIG_DIR',
                       FILE='.credentials.json', NEWDOC=str(document), LOG=str(self.root / 'login.log'))
        default = self.root / 'configuration' / 'baton' / 'provider-checks.json'
        sources = self.root / '.config' / 'baton' / 'broker'
        for argv, env, with_source in ((['--config', str(default)], {}, True),
                                       ([], {'PROVIDER_CHECKS_CONFIG': str(default)}, True),
                                       ([], {}, True),
                                       (['--config', str(default)], {}, False)):
            with self.subTest(argv=argv, env=env, with_source=with_source):
                __import__('shutil').rmtree(self.root / 'configuration', ignore_errors=True)
                __import__('shutil').rmtree(self.root / '.config', ignore_errors=True)
                default.parent.mkdir(parents=True)
                default.write_text(json.dumps({'accounts': []}))                    # invalid: accounts must be nonempty
                if with_source:
                    self.broker('claude-main', ('.credentials.json',))
                result = subprocess.run([sys.executable, '-B', tool, '--timeout', '7'] + argv, env=dict(environ, **env),
                                        cwd=self.root, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('Configuration unavailable or invalid: ' + str(default), result.stderr)
                printed = result.stderr.split(' Fix: ', 1)[1].splitlines()[0]
                steps = [shlex.split(step) for step in printed.split(' && ')]
                aside = steps[0][-1]
                self.assertEqual(steps[1], ['mv', '-T', str(default), aside])
                self.assertEqual(len(steps), 3 if with_source else 6)
                ran = subprocess.run(['bash', '-c', printed], env=dict(environ, **env), cwd='/', capture_output=True,
                                     text=True, timeout=60)
                self.assertEqual(ran.returncode, 0, printed + '\n' + ran.stdout + ran.stderr)
                self.assertIn('CLAUDE\nLOGIN        ACCOUNT\nclaude-main  -        undetermined\n', ran.stdout)
                self.assertNotIn('discovered', ran.stdout)
                self.assertFalse(default.exists())
                self.assertEqual(json.loads(Path(aside).read_text()), {'accounts': []})
                self.assertTrue(sources.is_dir())

    def test_typed_paths_are_resolved_once_by_their_real_path(self):
        """06I review r2 (owner rule: realpath at entry, never lexical): `hop/../example/instance.json`, `hop` a link
        to `deep/sub`, is `deep/example/instance.json` -- what is read and what is printed."""
        (self.root / 'deep' / 'sub').mkdir(parents=True)
        (self.root / 'deep' / 'example').mkdir()
        (self.root / 'hop').symlink_to(self.root / 'deep' / 'sub')
        (self.root / 'deep' / 'example' / 'instance.json').write_text('{}')
        (self.root / 'example').mkdir()
        (self.root / 'example' / 'instance.json').write_text('{}')     # the lexical reading, which must not be used
        tool = str((ROOT / 'tools/provider_checks.py').resolve())
        for argv, env in ((['--instance', 'hop/../example/instance.json'], {}),
                          ([], {'BATON_INSTANCE': 'hop/../example/instance.json'})):
            with self.subTest(argv=argv, env=env):
                result = subprocess.run([sys.executable, '-B', tool, '--timeout', '7'] + argv, env=dict(self.env, **env),
                                        cwd=self.root, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('instance ' + str(self.root / 'deep' / 'example' / 'instance.json'), result.stderr)
                self.assertNotIn(str(self.root / 'example' / 'instance.json') + ' ', result.stderr)

    def test_a_configured_home_is_never_tilde_expanded(self):
        """06I (owner): a `home` in the configuration is an absolute path; one holding `~` is refused, naming the
        home directory to write instead, and is never read as HOME's."""
        (self.root / '.claude').mkdir()
        for home in ('~/.claude', '/x/~/y'):
            with self.subTest(home=home):
                path = self.root / 'tilde.json'
                path.write_text(json.dumps({'accounts': [{'provider': 'claude', 'label': 'c', 'home': home}]}))
                result = self.invoke(path)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("home '" + home + "' holds a ~, which Baton never expands; write the full path (your home "
                              "directory is " + str(self.root) + ")", result.stderr)
                self.assertFalse((self.root / 'calls').exists())
        link = self.root / 'link'
        link.symlink_to(self.root / '.claude')
        self.assertEqual(checks.location(str(link)), str(self.root / '.claude'))     # a home by its real path

    def test_just_provider_checks_runs_the_tool_and_broker_accounts_stays_retired(self):
        """0H8 (owner 2026-12-27): `just provider-checks` -- v12's recipe and the repository root's, which forwards to
        it -- runs this tool with its arguments: the default configuration (live where it says so), or the one named.
        `just broker-accounts` stays retired (04S) and names the installed commands."""
        just=shutil.which('just')
        self.assertIsNotNone(just, 'just is required to verify the real recipe')
        default=Path(self.env['XDG_CONFIG_HOME'])/'baton/provider-checks.json'
        default.parent.mkdir(parents=True)
        shutil.copyfile(self.config([('codex','good'),('claude','good')]),default)
        named=self.config([('codex','quota'),('claude','good')])
        for justfile in (ROOT.parent/'justfile',ROOT.parent.parent/'justfile'):
            with self.subTest(justfile=str(justfile)):
                result=self.invoke(command=[just,'--justfile',str(justfile),'provider-checks','--timeout','2'])
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
                self.assertIn('\n2 accounts, 0 failed, checked ',result.stdout)
                result=self.invoke(command=[just,'--justfile',str(justfile),'provider-checks','--timeout','2','--config',str(named)])
                self.assertEqual(result.returncode,1,result.stdout+result.stderr)
                # Review r1 item 4: a failed live check keeps the allowance it measured; its verdict is under --details.
                self.assertRegex(result.stdout,r'\nCODEX\nLOGIN        ACCOUNT  5-HOUR  WEEKLY  RESETS\ncodex quota  -        24\.5%   80%     \d+d \d+h \d+m\n\n2 accounts, 1 failed, checked ')
                self.assertNotIn('usage-limited',result.stdout)
                self.assertNotIn('retired',result.stderr)
        result=self.invoke(command=[just,'--justfile',str(ROOT.parent/'justfile'),'broker-accounts','status'])
        self.assertNotEqual(result.returncode,0)
        for words in ('account list --instance','account login','account refresh'):
            self.assertIn('baton-v12-stack '+words,result.stderr)

    def test_aggregate_entrypoint_spaces_and_environment(self):
        path=self.config([('codex','good'),('claude','good')])
        result=self.invoke(path,timeout='2')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('\n2 accounts, 0 failed, checked ',result.stdout)
        calls=self.calls();self.assertEqual(len(calls),5)
        for call in calls:
            self.assertIn('homes with spaces',call['home'])
            self.assertEqual(call['overrides'],{})
            self.assertNotEqual(call['cwd'],str(ROOT))
        # Claude's block comes first (owner 2026-12-28): claude login, live; codex login, live, usage.
        self.assertIn('--no-session-persistence',calls[1]['argv'])
        self.assertIn('--ignore-user-config',calls[3]['argv'])
        self.assertNotIn('DO-NOT-PRINT',result.stdout+result.stderr)

    def test_mixed_outcomes_continue_and_do_not_expose_diagnostics(self):
        p=self.config([('codex','quota'),('claude','auth'),('codex','malformed'),('claude','good')])
        result=self.invoke(p)
        self.assertEqual(result.returncode,1)
        for word in ('usage-limited','not-logged-in','authentication-error','inconclusive','[claude/claude good] source ~/homes with spaces/good (interactive home, live check)\n  login: ok; live: ok'):
            self.assertIn(word,result.stdout)
        # 06Q: the provider's own not-logged-in verdict names this home's exact login command.
        auth=self.root/'homes with spaces'/'auth'
        self.assertIn("login: not-logged-in; live: authentication-error\n  fix: `CLAUDE_CONFIG_DIR="+shlex.quote(str(auth))+" claude auth login`",result.stdout)
        self.assertEqual(len(self.calls()),10)
        self.assertNotIn('DO-NOT-PRINT',result.stdout+result.stderr)

    def test_default_locator_and_default_homes_ignore_inherited_homes(self):
        for name in ('.codex','.claude'):(self.root/name).mkdir()
        p=Path(self.env['XDG_CONFIG_HOME'])/'baton/provider-checks.json'
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({'accounts':[{'provider':v,'label':v} for v in ('codex','claude')]}))
        # Job 043: without the opt-in, the interactive homes are read for timing only.
        self.assertIn('interactive home, read-only',self.invoke().stdout)
        self.assertFalse((self.root/'calls').exists())
        self.assertEqual(self.invoke(command=[sys.executable,'-B',str(ROOT/'tools/provider_checks.py'),'--timeout','2','--live']).returncode,0)
        self.assertEqual({c['home'] for c in self.calls()},{str(self.root/'.codex'),str(self.root/'.claude')})
        with patch.dict(os.environ,self.env,clear=True):
            before=dict(os.environ);checks.child_environment('codex','/selected');self.assertEqual(dict(os.environ),before)

    def test_missing_and_invalid_config_fail_before_any_cli(self):
        self.assertEqual(self.invoke().returncode,2)
        p=self.root/'bad.json'
        for doc in ({'accounts':[]},{'accounts':[{'provider':'other','label':'bad'}]}, {'accounts':[{'provider':'codex','label':'ok','home':'relative'}]}):
            p.write_text(json.dumps(doc));self.assertEqual(self.invoke(p).returncode,2)
        self.assertFalse((self.root/'calls').exists())

    def test_missing_cli_and_home_continue(self):
        p=self.config([('codex','good'),('claude','good')])
        self.env['PATH']=str(self.bin)
        (self.bin/'codex').unlink()
        result=self.invoke(p)
        self.assertEqual(result.returncode,1)
        self.assertIn('missing-cli',result.stdout)
        self.assertIn('[claude/claude good] source ~/homes with spaces/good (interactive home, live check)\n  login: ok; live: ok',result.stdout)
        doc=json.loads(p.read_text());doc['accounts'][0]['home']=str(self.root/'absent');p.write_text(json.dumps(doc))
        self.assertIn('missing-home',self.invoke(p).stdout)

    def child_stopped(self):
        pid=int((self.root/'child').read_text())
        for _ in range(50):
            status=Path(f'/proc/{pid}/stat')
            if not status.exists() or status.read_text().split()[2]=='Z':return
            time.sleep(.02)
        self.fail('fake descendant survived check cleanup')

    def test_timeout_cleans_process_group_and_continues(self):
        result=self.invoke(self.config([('codex','hang'),('claude','good')]),timeout='.2')
        self.assertEqual(result.returncode,1)
        self.assertIn('timeout',result.stdout)
        self.assertIn('[claude/claude good] source ~/homes with spaces/good (interactive home, live check)\n  login: ok; live: ok',result.stdout)
        self.child_stopped()

    def test_sigterm_cleans_process_group(self):
        p=self.config([('codex','interrupt')])
        proc=subprocess.Popen([sys.executable,'-B',str(ROOT/'tools/provider_checks.py'),'--config',str(p)],env=self.env,cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            deadline=time.monotonic()+3
            while not (self.root/'child').exists() and time.monotonic()<deadline:time.sleep(.02)
            self.assertTrue((self.root/'child').exists())
            proc.send_signal(signal.SIGTERM)
            out,err=proc.communicate(timeout=3)
            self.assertEqual(proc.returncode,130,err)
            self.child_stopped()
        finally:
            if proc.poll() is None:proc.kill();proc.wait()
            proc.stdout.close();proc.stderr.close()

    def test_claude_variadic_parser_rejects_old_vector_accepts_delimited_prompt(self):
        path = self.config([('claude', 'good')])
        home = json.loads(path.read_text())['accounts'][0]['home']
        with patch.dict(os.environ, self.env, clear=True):
            env = checks.child_environment('claude', home)
        corrected = checks.commands('claude')[1]
        old = corrected.copy()
        old.remove('--')
        rejected = checks.run(old, env, str(self.root), 2)
        self.assertEqual(rejected[0], 1)
        self.assertIn('Invalid MCP configuration', rejected[2])
        self.assertTrue(checks.classify('claude', 'live', rejected).startswith('invocation-error (MCP config;'))
        accepted = checks.run(corrected, env, str(self.root), 2)
        self.assertEqual(checks.classify('claude', 'live', accepted), 'ok')
        call = self.calls()[-1]
        self.assertEqual(call['argv'][-2:], ['--', checks.PROMPT])

    def test_safe_local_invocation_diagnostics_and_unknown_exit(self):
        cases = [
            ('Error: Invalid MCP configuration: DO-NOT-PRINT', 'MCP config'),
            ('--mcp-config validation failed: DO-NOT-PRINT', 'MCP config'),
            ('Error: Invalid JSON provided to --settings DO-NOT-PRINT', 'settings'),
            ("error: unknown option 'DO-NOT-PRINT'", 'CLI options'),
        ]
        for diagnostic, category in cases:
            with self.subTest(category=category):
                verdict = checks.classify('claude', 'live', (1, '', diagnostic, None))
                self.assertIn('invocation-error (' + category, verdict)
                self.assertIn('docs/PROVIDER-CHECKS.md', verdict)
                self.assertNotIn('DO-NOT-PRINT', verdict)
        result = checks.classify('claude', 'live', (7, '', 'DO-NOT-PRINT unknown failure', None))
        self.assertIn('exit=7', result)
        self.assertNotIn('DO-NOT-PRINT', result)
        # A successful model response quoting an error is not a parser failure.
        out = json.dumps({'type':'result','subtype':'success','is_error':False,
                          'result':'unknown option: this is only text'})
        self.assertEqual(checks.classify('claude', 'live', (0, out, '', None)), 'ok')

    def test_usage_rpc_and_missing_claude_windows(self):
        result = self.invoke(self.config([('codex', 'good'), ('claude', 'good')]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r'\n  Session: 24\.5% remaining; resets in \d+d \d+h \d+m\n')
        self.assertIn('Weekly: 80% remaining', result.stdout)
        self.assertRegex(result.stdout, r'\n2 accounts, 0 failed, checked \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC\n$')
        self.assertNotIn('unavailable', result.stdout)
        self.assertNotIn('credits', result.stdout)
        self.assertEqual(result.stdout.count(', checked '), 1)
        self.assertNotIn('Observed:', result.stdout)
        for field in ('remaining=', 'window_minutes=', 'source=', 'status=', 'usage: unknown'):
            self.assertNotIn(field, result.stdout)
        self.assertEqual([c['phase'] for c in self.calls()], ['login', 'live', 'login', 'live', 'usage'])
        self.assertNotIn('DO-NOT-PRINT', result.stdout + result.stderr)

    def test_usage_failures_are_unknown_not_login_failures(self):
        for mode, status in [('rpc-error', 'provider rejected the usage query'), ('rpc-malformed', 'invalid or interrupted provider response'),
                             ('rpc-exit', 'provider returned no usage response'), ('rpc-overflow', 'provider response exceeded the size limit'),
                             ('rpc-timeout', 'provider query timed out')]:
            with self.subTest(mode=mode):
                result = self.invoke(self.config([('codex', mode)]), timeout='.3')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn('Usage unavailable:', result.stdout)
                self.assertNotIn(status, result.stdout)
                self.assertNotIn('Session:', result.stdout)
                self.assertNotIn('Weekly:', result.stdout)
                self.assertIn('1 accounts, 0 failed', result.stdout)
                self.assertNotIn('DO-NOT-PRINT', result.stdout + result.stderr)
        self.child_stopped()

    def test_claude_collects_from_existing_live_process_only(self):
        result = self.invoke(self.config([('claude', 'quota-stream'), ('claude', 'good')]))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r'\n  Session: 87% remaining; resets in \d+d \d+h \d+m\n')
        self.assertNotIn('Weekly:', result.stdout)
        # 0J5: a live-checked home says who it is too (this fixture home holds no saved login), each block its own paragraph.
        self.assertIn('\n\n[claude/claude good] source ~/homes with spaces/good (interactive home, live check)\n  login: ok; live: ok\n'
                      '  account: unknown: no saved login (.credentials.json)\n\n2 accounts', result.stdout)
        self.assertEqual([c['phase'] for c in self.calls()], ['login', 'live', 'login', 'live'])
        self.assertTrue(all(c['overrides'] == {} for c in self.calls()))

    def test_an_unsuccessful_stream_without_a_terminal_result_is_still_classified(self):
        """R1: a recognized diagnostic on stdout must not be lost.

        `claude_events` answers no unique terminal result for an error-only
        stream AND for conflicting results. Both stay unsuccessful; what this
        case adds is that the provider's own diagnostic is still categorized,
        and that an unknown one stays unclassified without disclosure.
        """
        def live(code, out, err=''):
            return checks.classify('claude', 'live', (code, out, err, None))

        def error(message):
            return json.dumps({'type': 'error', 'message': message})

        self.assertEqual(live(1, error('usage limit reached')), 'usage-limited')
        self.assertEqual(live(1, error('authentication failed')),
                         'authentication-error')
        self.assertEqual(live(1, '', 'authentication failed'),
                         'authentication-error')
        # AN UNKNOWN DIAGNOSTIC STAYS UNCLASSIFIED AND STAYS PRIVATE.
        unknown = live(1, error('DO-NOT-PRINT strange trouble'))
        self.assertTrue(unknown.startswith('failed (unclassified; exit=1'),
                        unknown)
        for secret in ('DO-NOT-PRINT', 'strange', 'trouble'):
            self.assertNotIn(secret, unknown)
        # QUOTA NEVER MANUFACTURES SUCCESS: a zero exit with no unique terminal
        # result is inconclusive, whatever the stream says.
        self.assertEqual(live(0, error('usage limit reached')), 'inconclusive')
        self.assertEqual(live(0, ''), 'inconclusive')
        # CONFLICTING TERMINAL RESULTS: unsuccessful, and still classified.
        terminal = {'type': 'result', 'subtype': 'success', 'is_error': False,
                    'result': 'pong', 'session_id': 'one'}
        both = '\n'.join(json.dumps(one) for one in (terminal, terminal))
        self.assertEqual(live(0, both), 'inconclusive')
        self.assertEqual(live(1, both + '\n' + error('usage limit reached')),
                         'usage-limited')

    def test_a_claude_quota_stream_is_classified_through_the_fake_cli(self):
        """The same correction end to end, through the existing fake mode.

        The fake's `quota` mode writes the structured stdout error and exits 1,
        which is exactly the shape R1 reproduced; the mixed-outcome case above
        only ever drove that mode for Codex.
        """
        result = self.invoke(self.config([('claude', 'quota')]))
        self.assertEqual(result.returncode, 1)
        self.assertIn('usage-limited', result.stdout)
        self.assertIn('login: ok', result.stdout)
        self.assertNotIn('DO-NOT-PRINT', result.stdout + result.stderr)

    def test_claude_sparse_stream_validation_and_attribution(self):
        terminal = {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'pong', 'session_id': 'one'}
        def event(kind='five_hour', used=.13, reset=200, session='one'):
            return {'type': 'rate_limit_event', 'session_id': session,
                    'rate_limit_info': {'rateLimitType': kind, 'utilization': used, 'resetsAt': reset, 'status': 'allowed'}}
        def sample(events, end=terminal, code=0, status=None):
            return (code, '\n'.join(json.dumps(e) for e in events + ([end] if end is not None else [])), '', status)
        def quota(events, **kw):
            return checks.claude_allowance(sample(events, **kw), 100)
        self.assertAlmostEqual(quota([event(), event('seven_day', .58)])['weekly']['remaining'], 42)
        for used, expected in [(0, 100), (1, 0), (.5, 50)]:
            self.assertEqual(quota([event(used=used)])['session']['remaining'], expected)
        for used in [None, True, '0.13', -.1, 1.1, float('nan'), float('inf'), 10**400]:
            self.assertIsNone(quota([event(used=used)])['session']['remaining'])
        for reset in [None, True, '200', -1, float('inf')]:
            self.assertIsNone(quota([event(reset=reset)])['session']['reset'])
        self.assertIsNone(quota([event(reset=100)])['session']['remaining'])
        # 0J5 (review r1): a per-model window is kept, under the name the usage endpoint gives it too.
        # 0JD round 5 (class rule): only five_hour and seven_day are windows; any other key, per-model ones included, is none.
        for kind in ['overage', 'other', 'seven_day_', 'seven_day_Bad-Name', 'seven_day_opus', 'seven_day_spend_dollars', None, []]:
            self.assertEqual(set(quota([event(kind)])), {'session', 'weekly'})
            self.assertTrue(all(w['remaining'] is None for w in quota([event(kind)]).values()))
        for events, end in [([event(session='other')], terminal), ([event(session=None)], terminal),
                            ([event()], dict(terminal, session_id='')), ([event()], None),
                            ([event(), terminal], terminal),
                            ([event(), {'type':'system','subtype':'init','session_id':'other'}], terminal)]:
            self.assertTrue(all(w['remaining'] is None for w in quota(events, end=end).values()))
        self.assertEqual(quota([event(), event()])['session']['remaining'], 87)
        self.assertIsNone(quota([event(), event(used=.5)])['session']['remaining'])
        self.assertEqual(quota([event(), event(used=.5), event('seven_day', .5)])['weekly']['remaining'], 50)
        for status in ['timeout', 'output-limit']:
            self.assertIsNone(quota([event()], status=status)['session']['remaining'])
        for raw in ['bad', '[]', '{"type":"result"}\nbad']:
            self.assertIsNone(checks.claude_allowance((0, raw, '', None), 100)['session']['remaining'])
        # Missing/malformed quota cannot corrupt a valid terminal verdict.
        self.assertEqual(checks.classify('claude', 'live', sample([event(used='bad')])), 'ok')
        self.assertEqual(checks.classify('claude', 'live', sample([event()], end=None)), 'inconclusive')
        self.assertEqual(checks.classify('claude', 'live', sample([event(), terminal])), 'inconclusive')
        self.assertNotEqual(checks.classify('claude', 'live', sample([event()], code=1)), 'ok')
        failed = dict(terminal, subtype='error_during_execution', is_error=True, result='authentication failed')
        self.assertEqual(checks.classify('claude', 'live', sample([event()], end=failed)), 'authentication-error')
        # Current CLIs report utilization per window under unifiedWindows (observed 2026-12-12).
        unified = {'type':'rate_limit_event','session_id':'one','rate_limit_info':{'status':'allowed','rateLimitType':'five_hour','resetsAt':2000000000,
                   'unifiedWindows':{'five_hour':{'utilization':.1,'resetsAt':2000000000},'seven_day':{'utilization':.4,'resetsAt':2000003600},'other':{'utilization':.9}}}}
        windows = quota([unified])
        self.assertEqual((windows['session']['remaining'], windows['weekly']['remaining']), (90.0, 60.0))
        bad = {'type':'rate_limit_event','session_id':'one','rate_limit_info':{'unifiedWindows':{'seven_day':{'utilization':'bad'}}}}
        self.assertIsNone(quota([bad])['weekly']['remaining'])

    def test_compact_partial_missing_and_stale_usage_rendering(self):
        result = {'rateLimits': {'secondary': {'usedPercent': 52, 'windowDurationMins': 10080, 'resetsAt': 2000000000}}}
        lines = checks.render_usage(checks.allowance(result, 2000000000 - 3*86400 - 3600 - 60*5 - 7), 2000000000 - 3*86400 - 3600 - 60*5 - 7)
        self.assertEqual(lines, ['Weekly: 48% remaining; resets in 3d 1h 5m'])
        self.assertEqual(checks.render_usage(checks.allowance({}, 100), 100),
                         [])
        stale = checks.render_usage(checks.allowance(result, 2000000001), 2000000001)
        self.assertEqual(stale, [])
        result['rateLimits']['secondary']['usedPercent'] = None
        self.assertEqual(checks.render_usage(checks.allowance(result, 100), 100), [])
        result['rateLimits']['secondary']['usedPercent'] = 52
        result['rateLimits']['secondary']['resetsAt'] = None
        self.assertIn('Weekly: 48% remaining; reset not reported', checks.render_usage(checks.allowance(result, 100), 100))

    def test_usage_window_validation_and_bucket_selection(self):
        def read(primary, secondary=None, **extra):
            return checks.allowance({'rateLimits': {'primary': primary, 'secondary': secondary}, **extra}, 100)
        def window(used=25, minutes=300, reset=200):
            return {'usedPercent': used, 'windowDurationMins': minutes, 'resetsAt': reset}
        for used, expected in [(0, 100), (100, 0), (25.5, 74.5)]:
            self.assertEqual(read(window(used))['session']['remaining'], expected)
        for used in [None, True, '20', -1, 101, float('nan'), float('inf'), 10**400]:
            self.assertIsNone(read(window(used))['session']['remaining'])
        for minutes in [None, True, '300', 0, -1, 1440, 10079]:
            result = read(window(minutes=minutes))
            self.assertTrue(all(v['remaining'] is None for v in result.values()))
        for reset in [None, True, '200', -1, float('nan'), float('inf'), 10**400]:
            result = read(window(reset=reset))['session']
            self.assertIsNone(result['reset'])
            self.assertEqual(result['remaining'], 75)
        for reset in [0, 99, 100]:
            result = read(window(reset=reset))['session']
            self.assertIsNone(result['remaining'])
            self.assertEqual(result['reason'], 'stale-reset')
        result = read(window(), window(minutes=60))['session']
        self.assertIsNone(result['remaining'])
        self.assertEqual(result['reason'], 'ambiguous-windows')
        self.assertEqual(read(window(minutes=10080), window())['weekly']['remaining'], 75)
        for buckets in [{}, [], {'other': {'primary': window()}}]:
            self.assertIsNone(read(window(), rateLimitsByLimitId=buckets)['session']['remaining'])
        self.assertEqual(read(window(), rateLimitsByLimitId=None)['session']['remaining'], 75)
        for doc in [None, {}, {'rateLimits': {'credits': {'balance': 500}}},
                    {'rateLimits': {'limitId': 'other', 'primary': window()}}]:
            self.assertTrue(all(v['remaining'] is None for v in checks.allowance(doc, 100).values()))

    def test_a_live_checked_home_adds_its_account_and_keeps_every_live_window(self):
        """0J5: an interactive home keeps its live check (the fake CLI) and its stream's windows, per-model ones too, and
        adds its account line, read through the injected opener after the CLI ran."""
        path = self.config([('claude', 'models-stream')])
        home = self.root / 'homes with spaces' / 'models-stream'
        (home / '.credentials.json').write_text(json.dumps({'claudeAiOauth': {'accessToken': CLAUDE_TOKEN, 'refreshToken': 'SECRET-R',
                                                                               'expiresAt': 4102444800000, 'scopes': ['user:inference']}}))
        (home / '.credentials.json').chmod(0o600)
        fake = FakeProviders({checks.CLAUDE_PROFILE_URL: {'account': {'email': 'me@example.com'}, 'organization': {'name': 'Mine'}}})
        code, out, err = run_main(self, fake, '--details', '--config', str(path), env=self.env)
        self.assertEqual(code, 0, out + err)
        self.assertIn('[claude/claude models-stream] source ~/homes with spaces/models-stream (interactive home, live check)\n'
                      '  login: ok; live: ok\n  account: me@example.com | Mine\n'
                      '  Session: 75% remaining; resets in 1h 0m\n  Weekly: 50% remaining; resets in 1d 0h 0m\n'
                      '\n1 accounts', out)
        self.assertNotIn('Opus', out)
        self.assertEqual([c['phase'] for c in self.calls()], ['login', 'live'])
        self.assertEqual([url for _, url, _, _ in fake.requests], [checks.CLAUDE_PROFILE_URL])
        # 0JD: by default the same reading is the home's table row.
        code, out, err = run_main(self, fake, '--config', str(path), env=self.env)
        self.assertIn('CLAUDE\nLOGIN                 ACCOUNT         5-HOUR  WEEKLY  RESETS\n'
                      'claude models-stream  me@example.com  75%     50%     1d 0h 0m\n\n1 accounts, 0 failed, checked ', out)

    def test_a_live_home_whose_token_has_expired_and_reports_no_window_says_expired(self):
        """Review r2 EDGE: a live check that measured nothing keeps the saved token's confirmed expiry as its word."""
        path = self.config([('claude', 'good')])
        home = self.root / 'homes with spaces' / 'good'
        (home / '.credentials.json').write_text(json.dumps({'claudeAiOauth': {'accessToken': CLAUDE_TOKEN, 'refreshToken': 'SECRET-R',
                                                                               'expiresAt': 1767225600000, 'scopes': ['user:inference']}}))
        (home / '.credentials.json').chmod(0o600)
        fake = FakeProviders({})
        code, out, err = run_main(self, fake, '--config', str(path), env=self.env)
        self.assertEqual(code, 0, out + err)
        self.assertTrue(out.startswith('CLAUDE\nLOGIN        ACCOUNT\nclaude good  -        expired\n'), out)
        self.assertEqual(fake.requests, [])

    def test_a_live_checked_codex_home_shows_every_feature_limit_the_app_server_lists(self):
        """Review r2 item 7: the app-server's other buckets are shown as the HTTP path shows them, by limit name;
        a name two features share is spelled with each one's id, and an unusable id is skipped."""
        path = self.config([('codex', 'rpc-features')])
        code, out, err = run_main(self, FakeProviders({}), '--details', '--config', str(path), env=self.env)
        self.assertEqual(code, 0, out + err)
        self.assertIn('  login: ok; live: ok\n  account: unknown: no saved login (auth.json)\n'
                      '  Weekly: 80% remaining; resets in 1d 0h 0m\n'
                      '  GPT-5.3-Codex-Spark session: 50% remaining; resets in 1h 0m\n'
                      '  Shared (feature_a) session: 90% remaining; resets in 1h 0m\n'
                      '  Shared (feature_b) session: 70% remaining; resets in 1h 0m\n\n1 accounts', out)
        self.assertEqual([c['phase'] for c in self.calls()], ['login', 'live', 'usage'])

    def test_a_configuration_never_hides_a_broker_login(self):
        """0J5 review r1: broker sources the configuration does not name are checked too, once each."""
        named = self.broker('claude-named', ('.credentials.json',))
        self.broker('codex-other', ('auth.json',))
        self.broker('mystery')
        path = self.root / 'interactive.json'
        path.write_text(json.dumps({'accounts': [{'provider': 'claude', 'label': 'mine', 'home': str(named)}]}))
        result = self.invoke(path)
        out = result.stdout
        self.assertIn('config: ~/interactive.json\n', out)
        self.assertIn("skipped broker source 'mystery'", out)
        self.assertIn('1 broker logins shown below are not in the configuration\n', out)
        self.assertNotIn('plus ', out)
        self.assertEqual(out.count('source ~/.config/baton/broker/claude-named '), 1)
        self.assertIn('[codex/codex-other] source ~/.config/baton/broker/codex-other (broker login, read-only)', out)
        self.assertIn('2 accounts, 0 failed', out)
        self.assertFalse((self.root / 'calls').exists())

    def test_output_limit_and_ambiguous_zero_exit(self):
        result=self.invoke(self.config([('claude','overflow')]))
        self.assertEqual(result.returncode,1)
        self.assertIn('output-limit',result.stdout)
        self.assertEqual(checks.classify('codex','live',(0,'{"type":"turn.completed"}','',None)),'inconclusive')
        self.assertEqual(checks.classify('claude','live',(0,'{"type":"result","subtype":"success","is_error":false,"result":""}','',None)),'inconclusive')


    def write_credentials(self, mode):
        """Fixture credentials holding token-shaped strings that must never be echoed."""
        homes=self.root/'homes with spaces'
        stamp=1767225600  # 2026-01-01T00:00:00Z
        (homes/'good').mkdir(parents=True,exist_ok=True)
        (homes/'good'/'.credentials.json').write_text(json.dumps({'claudeAiOauth':{'accessToken':'sk-ant-oat-SECRET-ACCESS','refreshToken':'sk-ant-ort-SECRET-REFRESH','expiresAt':1767232800000,'scopes':['user:inference']}}))
        (homes/'good'/'auth.json').write_text(json.dumps({'OPENAI_API_KEY':'sk-SECRET-KEY','tokens':{'access_token':'SECRET-ACCESS','refresh_token':'SECRET-REFRESH','id_token':'SECRET-ID','account_id':'SECRET-ACCOUNT'},'last_refresh':'2026-01-01T00:30:00.123456Z'}))
        for name in ('.credentials.json','auth.json'):os.utime(homes/'good'/name,(stamp,stamp))

    def test_live_check_shows_no_access_token_timing_and_never_echoes_token_values(self):
        """06Q: the access token's age or expiry (refreshed automatically at next
        use) is never reported; a live check's own `login:` verdict is the login state."""
        path=self.config([('codex','good'),('claude','good')])
        self.write_credentials('good')
        result=self.invoke(path)
        self.assertEqual(result.returncode,0,result.stderr)
        # Real clock: the fixture access token is long expired, and that is not said.
        self.assertNotIn('saved login',result.stdout)
        for word in ('EXPIRED','expires','age ','Token:','CHANGED'):
            self.assertNotIn(word,result.stdout)
        for secret in ('SECRET','sk-ant','sk-','refresh_token','accessToken'):
            self.assertNotIn(secret,result.stdout+result.stderr)

    def test_timing_only_broker_account_launches_no_cli(self):
        """Job 03B: a broker source must have exactly one refresher, so a
        `timing` account reads the saved login only and never starts a CLI."""
        self.write_credentials('good')
        home=self.root/'homes with spaces'/'good'
        path=self.root/'timing.json'
        path.write_text(json.dumps({'accounts':[{'provider':'claude','label':'claude broker','home':str(home),'mode':'timing'},
                                                {'provider':'codex','label':'codex broker','home':str(home),'mode':'timing'}]}))
        result=self.invoke(path)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse((self.root/'calls').exists() and (self.root/'calls').read_text().strip(), 'a timing account launched a CLI')
        self.assertIn('[claude/claude broker] source ~/homes with spaces/good (interactive home, read-only)',result.stdout)
        self.assertEqual(sum(line.strip()=='saved login present' for line in result.stdout.splitlines()),2)
        self.assertIn('2 accounts, 0 failed',result.stdout)
        for secret in ('SECRET','sk-'):
            self.assertNotIn(secret,result.stdout+result.stderr)
        # A missing login is a failure with the provider's own login command for this home.
        path.write_text(json.dumps({'accounts':[{'provider':'claude','label':'gone','home':str(self.root/'absent'),'mode':'timing'}]}))
        result=self.invoke(path)
        self.assertEqual(result.returncode,1)
        self.assertIn("  LOGIN REQUIRED (no saved login); fix: `CLAUDE_CONFIG_DIR="+shlex.quote(str(self.root/'absent'))+" claude auth login`",result.stdout)
        # Unknown modes are refused.
        path.write_text(json.dumps({'accounts':[{'provider':'claude','label':'x','mode':'refresh'}]}))
        self.assertEqual(self.invoke(path).returncode,2)

    def broker(self, name, files=()):
        """A fake broker source with fixture (never real) credentials."""
        source=Path(self.env.get('BATON_BROKER_ROOT') or self.root/'.config/baton/broker')/name
        source.mkdir(parents=True)
        for file in files:
            (source/file).write_text(json.dumps({'claudeAiOauth':{'accessToken':'sk-ant-oat-SECRET','refreshToken':'sk-ant-ort-SECRET','expiresAt':4102444800000}} if file=='.credentials.json'
                                                else {'tokens':{'access_token':'SECRET-ACCESS','refresh_token':'SECRET-REFRESH'},'last_refresh':'2026-01-01T00:30:00Z'}))
        return source

    def test_043_no_config_discovers_broker_sources_timing_only_with_paths(self):
        self.broker('codex-pushcoin',('auth.json',))
        self.broker('claude-main',('.credentials.json',))
        self.broker('work',('auth.json',))            # provider from the file inside
        self.broker('mystery')                          # not inferable: skipped by name
        (self.root/'.codex').mkdir()                    # an interactive home is never discovered
        result=self.invoke()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        out=result.stdout
        self.assertIn('no config: discovered 3 broker sources under ~/.config/baton/broker',out)
        for provider,label in (('codex','codex-pushcoin'),('claude','claude-main'),('codex','work')):
            line=f'[{provider}/{label}] source ~/.config/baton/broker/{label} (broker login, read-only)'
            self.assertEqual(out.count(line),1,out)
        self.assertIn("skipped broker source 'mystery'",out)
        self.assertNotIn('.codex',out)
        self.assertEqual(sum(l.strip()=='saved login present' for l in out.splitlines()),3)
        self.assertIn('3 accounts, 0 failed',out)
        self.assertFalse((self.root/'calls').exists(),'a broker source launched a CLI')
        for secret in ('SECRET','sk-'):self.assertNotIn(secret,out+result.stderr)

    def test_043_live_is_opt_in_and_never_reaches_a_broker_source(self):
        source=self.broker('claude-main',('.credentials.json',))
        live=self.root/'homes with spaces'/'good';live.mkdir(parents=True)
        path=self.root/'mixed.json'
        path.write_text(json.dumps({'accounts':[{'provider':'claude','label':'interactive','home':str(live)},
                                                {'provider':'claude','label':'broker','home':str(source),'mode':'live'}]}))
        result=self.invoke(path)
        self.assertIn('config: ~/mixed.json',result.stdout)
        self.assertIn('[claude/interactive] source ~/homes with spaces/good (interactive home, read-only)',result.stdout)
        self.assertIn('[claude/broker] source ~/.config/baton/broker/claude-main (broker login, read-only)',result.stdout)
        self.assertFalse((self.root/'calls').exists())
        result=self.invoke(command=[sys.executable,'-B',str(ROOT/'tools/provider_checks.py'),'--timeout','2','--details','--live','--config',str(path)])
        self.assertIn('[claude/interactive] source ~/homes with spaces/good (interactive home, live check)\n  login: ok; live: ok',result.stdout)
        self.assertIn('(broker login, read-only)',result.stdout)
        self.assertEqual({call['home'] for call in self.calls()},{str(live)})

    def test_043_a_home_under_BATON_BROKER_ROOT_or_with_broker_markers_is_never_live(self):
        self.env['BATON_BROKER_ROOT']=str(self.root/'elsewhere broker')
        source=self.broker('claude-main',('.credentials.json',))
        marked=self.root/'homes with spaces'/'marked';marked.mkdir(parents=True)
        (marked/'auth.json').write_text(json.dumps({'last_refresh':'2026-01-01T00:30:00Z'}))
        (marked/'auth.json.broker-lock').write_text('')
        path=self.root/'live.json'
        path.write_text(json.dumps({'accounts':[{'provider':'claude','label':'rooted','home':str(source),'mode':'live'},
                                                {'provider':'codex','label':'marked','home':str(marked),'mode':'live'}]}))
        result=self.invoke(command=[sys.executable,'-B',str(ROOT/'tools/provider_checks.py'),'--timeout','2','--details','--live','--config',str(path)])
        self.assertFalse((self.root/'calls').exists(),'a broker source launched a CLI')
        self.assertIn('[claude/rooted] source ~/elsewhere broker/claude-main (broker login, read-only)',result.stdout)
        self.assertIn('[codex/marked] source ~/homes with spaces/marked (broker login, read-only)',result.stdout)
        # Discovery lists the same root.
        result=self.invoke()
        self.assertIn('no config: discovered 1 broker sources under ~/elsewhere broker',result.stdout)
        self.assertIn('[claude/claude-main] source ~/elsewhere broker/claude-main (broker login, read-only)',result.stdout)
        self.assertFalse((self.root/'calls').exists())

    def test_043_missing_broker_directory_and_missing_source(self):
        result=self.invoke()
        self.assertEqual(result.returncode,2)
        self.assertIn('no broker sources under ~/.config/baton/broker',result.stderr)
        self.broker('codex-empty')
        result=self.invoke()
        self.assertEqual(result.returncode,1)
        self.assertIn('[codex/codex-empty] source ~/.config/baton/broker/codex-empty (broker login, read-only)\n'
                      "  LOGIN REQUIRED (no saved login); fix: `"+shlex.join([sys.executable,str((ROOT/'tools/broker_accounts.py').resolve()),
                      '--root',str(self.root/'.config/baton/broker'),'login','codex-empty'])+"`",result.stdout)
        # Item 2: a surviving in-flight marker is the broker's own RELOGIN verdict, not success.
        source=self.broker('claude-marked',('.credentials.json',))
        (source/'.credentials.json.broker-inflight').write_text('')
        result=self.invoke()
        self.assertEqual(result.returncode,1)
        self.assertIn('  LOGIN REQUIRED (in-flight marker present (RELOGIN)); fix: `',result.stdout)
        self.assertFalse((self.root/'calls').exists())

    def test_one_long_term_login_decision_and_one_runnable_fix(self):
        """06Q: `Account.login_state` is the one decision; `login_fix` the one absolute, quoted command.
        LOGIN REQUIRED only for an established lapse; an unreadable login is said with its fix."""
        Account=checks.broker_accounts.Account
        home=self.root/'home with space';home.mkdir()
        claude,codex=Account(home,'claude'),Account(home,'codex')
        self.assertEqual(claude.login_state(),('required','no saved login'))
        (home/'.credentials.json').write_text('{not json SECRET')
        (home/'auth.json').write_text(json.dumps({'tokens':{'access_token':'SECRET'}}))
        self.assertEqual(claude.login_state(),('unreadable','not valid JSON'))
        self.assertEqual(codex.login_state(),('required','no refresh token'))
        self.assertEqual(codex.login_words(broker=False)[1],
                         "LOGIN REQUIRED (no refresh token); fix: `CODEX_HOME="+shlex.quote(str(home))+" codex login --device-auth`")
        # Unparseable broker login: replaced only on explicit --force, through this instance.
        selector=self.root/'inst dir'/'instance.json'
        self.assertEqual(claude.login_words(selector=selector)[1],
                         "cannot read saved login: not valid JSON; fix: `"
                         +shlex.join(['baton-v12-stack','account','login','home with space','--instance',str(selector),
                                      '--broker-root',str(self.root),'--force'])+"`")
        # A Codex API key alone is a login for an interactive home only; the broker refuses it.
        (home/'auth.json').write_text(json.dumps({'OPENAI_API_KEY':'sk-SECRET'}))
        self.assertEqual(codex.login_state(broker=False),(None,None))
        self.assertEqual(codex.login_state()[0],'required')
        self.assertIn('API key only',codex.login_state()[1])
        # A present refresh token is present, whatever the access token's expiry.
        (home/'.credentials.json').write_text(json.dumps({'claudeAiOauth':{'accessToken':'SECRET','refreshToken':'SECRET-R','expiresAt':1}}))
        self.assertEqual(claude.login_words(),(None,'saved login present'))
        if os.geteuid()!=0:
            # Permission denied is not a lapse: its fix is the modes, never a login.
            os.chmod(home/'.credentials.json',0)
            state,words=claude.login_words(selector=selector)
            self.assertEqual(state,'unreadable')
            self.assertEqual(words,"cannot read saved login: cannot inspect "+str(home/'.credentials.json')+": Permission denied; fix: `chmod 700 "+shlex.quote(str(home))
                             +" && chmod 600 "+shlex.quote(str(home/'.credentials.json'))+"`")
            os.chmod(home/'.credentials.json',0o600)
        # A recorded invalid_grant is a known lapse.
        (home/'.credentials.json.broker-relogin').write_text('invalid_grant\n')
        self.assertEqual(claude.login_state(),('required','refresh refused with invalid_grant'))
        # A broker source whose name has no provider prefix is renamed first, so `login` finds it.
        fix=Account(home,'claude').login_fix('required')
        target=shlex.quote(str(self.root/'claude-home with space'))
        self.assertTrue(fix.startswith('fix: `test ! -e '+target+' && test ! -L '+target+' && mv -T '+shlex.quote(str(home))+' '+target+' && '),fix)
        self.assertNotIn('SECRET',repr([one.login_words(broker=b) for one in (claude,codex) for b in (True,False)]))

    def test_a_check_naming_another_provider_than_the_prefix_is_refused_without_a_fix(self):
        """06Q review r3: a configured codex check of broker account `claude-a` with a malformed
        auth.json is PROVIDER MISMATCH with no command, and fails; nothing is launched."""
        source=self.broker('claude-a',('.credentials.json',))
        (source/'auth.json').write_text('{bad')
        path=self.root/'mismatch.json'
        path.write_text(json.dumps({'accounts':[{'provider':'codex','label':'x','home':str(source),'mode':'timing'}]}))
        result=self.invoke(path)
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        self.assertIn('  PROVIDER MISMATCH (checked as codex but claude-a is a claude account; its auth.json is not '
                      "this account's login); no fix command: name provider claude for "+str(source),result.stdout)
        self.assertNotIn('--force',result.stdout)
        self.assertFalse((self.root/'calls').exists())

    def test_account_login_is_named_only_for_this_instances_own_root(self):
        """06Q: `account login --instance` resolves the name in that instance's root, so a
        configured broker home of another root gets its own root's command instead."""
        root=self.root/'ours';(root/'claude-x').mkdir(parents=True)
        other=self.root/'theirs'/'claude-x';other.mkdir(parents=True)
        (other/'.credentials.json.broker-lock').write_text('')
        instance=self.root/'i'/'instance.json'
        with patch.object(checks,'selected_root',return_value=(root,'named by the instance')):
            self.assertEqual(checks.login_account('claude',root/'claude-x',root,str(instance))[1:],(True,str(instance)))
            account,broker,selector=checks.login_account('claude',other,root,str(instance))
        self.assertEqual((broker,selector),(True,None))
        self.assertIn('--root '+str(other.parent)+' login claude-x',account.login_fix('required'))
        # Review r2 C-b: `--credential-sources` selected root B to check, but the instance's OWN root is A,
        # so `account login --instance` (which acts on A) is never named for B's account.
        with patch.object(checks,'selected_root',return_value=(other.parent,'named by the instance')):
            self.assertEqual(checks.login_account('claude',root/'claude-x',root,str(instance))[2],None)
        # An instance whose root cannot be read names no instance at all.
        with patch.object(checks,'selected_root',side_effect=ValueError('no registry')):
            self.assertEqual(checks.login_account('claude',root/'claude-x',root,str(instance))[2],None)


CLAUDE_TOKEN = 'sk-ant-oat01-SECRET-CLAUDE-ACCESS'
CODEX_TOKEN = fixture_jwt({'exp': 4102444800, 'SECRET': 'CODEX-ACCESS'})
SECRETS = ('SECRET', 'sk-ant', CLAUDE_TOKEN, CODEX_TOKEN)


class FakeProviders:
    """The injected opener (no live calls): records each request and answers per URL with a document or an exception."""
    def __init__(self, answers):
        self.answers, self.requests = answers, []

    def __call__(self, request, timeout):
        self.requests.append((request.get_method(), request.full_url, dict(request.header_items()), timeout))
        answer = self.answers[request.full_url]
        if isinstance(answer, BaseException):
            raise answer
        return FixtureAnswer(answer if isinstance(answer, bytes) else json.dumps(answer).encode())


def _refused(code):
    import urllib.error
    return urllib.error.HTTPError('https://refused.invalid', code, 'refused', {}, None)


class AccountsAndAllowance(unittest.TestCase):
    """0J5 (owner 2026-12-28): every account says which account it is and what is left, read-only, through an
    injected opener standing in for the provider endpoints; no token is ever printed, logged or refreshed."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='provider-account-test-')
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.broker = self.home / '.config/baton/broker'
        env = {'HOME': str(self.home), 'XDG_CONFIG_HOME': str(self.home / 'xdg')}
        for name in ('BATON_BROKER_ROOT', 'BATON_INSTANCES_ROOT', 'BATON_INSTANCE', 'BATON_CREDENTIAL_SOURCES', 'PROVIDER_CHECKS_CONFIG'):
            env[name] = None
        patcher = patch.dict(os.environ, {k: v for k, v in env.items() if v is not None})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in env:
            if env[name] is None:
                os.environ.pop(name, None)
        self.now = time.time()

    def source(self, name, *, expires=4102444800, id_claims=None):
        """A private broker source with fixture (never real) tokens, in the broker's own shape."""
        directory = self.broker / name
        directory.mkdir(parents=True, mode=0o700)
        if name.startswith('claude-'):
            file, document = '.credentials.json', {'claudeAiOauth': {
                'accessToken': CLAUDE_TOKEN, 'refreshToken': 'sk-ant-ort01-SECRET-REFRESH', 'expiresAt': expires * 1000,
                'scopes': ['user:inference', 'user:profile']}}
        else:
            claims = {'email': 'codex@example.com', 'https://api.openai.com/auth': {'chatgpt_plan_type': 'pro', 'organizations': [
                {'id': 'org-1', 'is_default': False, 'title': 'Other'}, {'id': 'org-2', 'is_default': True, 'title': 'Personal'}]}} if id_claims is None else id_claims
            file, document = 'auth.json', {'OPENAI_API_KEY': None, 'last_refresh': '2026-12-28T00:00:00Z', 'tokens': {
                'access_token': CODEX_TOKEN if expires == 4102444800 else fixture_jwt({'exp': expires}), 'refresh_token': 'SECRET-REFRESH',
                'id_token': claims if isinstance(claims, str) else fixture_jwt(claims), 'account_id': 'acct-1'}}
        place = directory / file
        place.write_text(json.dumps(document))
        place.chmod(0o600)
        return place

    def run_checks(self, opener, *argv):
        return run_main(self, opener, '--details', *argv)

    def claude_usage(self):
        return {'five_hour': {'utilization': 6.0, 'resets_at': self.at(3*3600 + 12*60)},
                'seven_day': {'utilization': 80, 'resets_at': self.at(2*86400 + 4*3600 + 13*60)},
                'seven_day_oauth_apps': None,
                'seven_day_spend_dollars': {'utilization': 20, 'resets_at': self.at(86400)},   # round 5: never a window
                'limits': [{'group': 'weekly', 'kind': 'weekly_scoped', 'percent': 0.0, 'resets_at': None,
                            'scope': {'model': {'display_name': 'Opus', 'id': None}}},
                           {'group': 'weekly', 'kind': 'weekly_scoped', 'percent': 37.5, 'resets_at': self.at(45*60),
                            'scope': {'model': {'display_name': 'Fable', 'id': None}}}],
                'extra_usage': {'is_enabled': True, 'monthly_limit': 'SECRET-CREDIT', 'used_credits': 9, 'utilization': 1}}

    def at(self, seconds):
        """An RFC 3339 instant `seconds` from now, with 30 s of slack for the run itself."""
        from datetime import datetime, timezone
        return datetime.fromtimestamp(self.now + seconds + 30, timezone.utc).isoformat()

    def providers(self, **overrides):
        answers = {checks.CLAUDE_PROFILE_URL: {'account': {'email': 'drift3@example.com', 'uuid': 'SECRET-UUID'},
                                               'organization': {'name': 'Drift Org'}},
                   checks.CLAUDE_USAGE_URL: self.claude_usage(),
                   checks.CODEX_USAGE_URL: {'plan_type': 'pro', 'rate_limit': {'allowed': True, 'limit_reached': False,
                       'primary_window': {'used_percent': 25, 'limit_window_seconds': 18000, 'reset_after_seconds': 1, 'reset_at': int(self.now) + 59*60 + 30},
                       'secondary_window': {'used_percent': 90, 'limit_window_seconds': 604800, 'reset_after_seconds': 1, 'reset_at': int(self.now) + 86400 + 30}},
                       'additional_rate_limits': [{'limit_name': 'GPT-5.3-Codex-Spark', 'metered_feature': 'codex_bengalfox', 'rate_limit': {
                           'primary_window': {'used_percent': 50, 'limit_window_seconds': 18000, 'reset_after_seconds': 1, 'reset_at': int(self.now) + 3600 + 30}}},
                           {'limit_name': None, 'metered_feature': 'other_feature', 'rate_limit': {
                           'secondary_window': {'used_percent': 1, 'limit_window_seconds': 604800, 'reset_after_seconds': 1, 'reset_at': int(self.now) + 2*86400 + 30}}},
                           {'limit_name': 'Shared', 'metered_feature': 'feature_a', 'rate_limit': {
                           'primary_window': {'used_percent': 10, 'limit_window_seconds': 18000, 'reset_after_seconds': 1, 'reset_at': int(self.now) + 3600 + 30}}},
                           {'limit_name': 'Shared', 'metered_feature': 'feature_b', 'rate_limit': {
                           'primary_window': {'used_percent': 30, 'limit_window_seconds': 18000, 'reset_after_seconds': 1, 'reset_at': int(self.now) + 3600 + 30}}},
                           {'limit_name': 'bad\nname', 'metered_feature': None, 'rate_limit': {'primary_window': {'used_percent': 1, 'limit_window_seconds': 18000}}}],
                       'credits': {'balance': 'SECRET-CREDIT'}}}
        answers.update(overrides)
        return FakeProviders(answers)

    def test_each_broker_login_names_its_account_and_every_window_left_grouped_by_provider(self):
        sources = [self.source(name) for name in ('codex-a', 'claude-drift-3')]
        before = [one.read_bytes() for one in sources]
        fake = self.providers()
        code, out, err = self.run_checks(fake)
        self.assertEqual(code, 0, out + err)
        head = out.split('\n\n')[0]
        self.assertTrue(head.startswith('broker root: ~/.config/baton/broker'), out)
        self.assertEqual(out.split('\n\n')[1:], [
            '[claude/claude-drift-3] source ~/.config/baton/broker/claude-drift-3 (broker login, read-only)\n'
            '  saved login present\n'
            '  account: drift3@example.com | Drift Org\n'
            '  Session: 94% remaining; resets in 3h 12m\n'
            '  Weekly: 20% remaining; resets in 2d 4h 13m\n'
            '  Opus: 100% remaining; reset not reported\n'
            '  Fable: 62.5% remaining; resets in 45m',
            '[codex/codex-a] source ~/.config/baton/broker/codex-a (broker login, read-only)\n'
            '  saved login present\n'
            '  account: codex@example.com | Personal\n'
            '  Session: 75% remaining; resets in 59m\n'
            '  Weekly: 10% remaining; resets in 1d 0h 0m\n'
            '  GPT-5.3-Codex-Spark session: 50% remaining; resets in 1h 0m\n'
            '  Other_feature weekly: 99% remaining; resets in 2d 0h 0m\n'
            '  Shared (feature_a) session: 90% remaining; resets in 1h 0m\n'
            '  Shared (feature_b) session: 70% remaining; resets in 1h 0m',
            out.split('\n\n')[-1]])
        self.assertRegex(out.split('\n\n')[-1], r'^2 accounts, 0 failed, checked .* UTC\n$')
        # Only the providers' own read-only endpoints, each with the current token in the header and a short timeout.
        self.assertEqual([(method, url) for method, url, _, _ in fake.requests],
                         [('GET', checks.CLAUDE_PROFILE_URL), ('GET', checks.CLAUDE_USAGE_URL), ('GET', checks.CODEX_USAGE_URL)])
        for _, url, headers, timeout in fake.requests:
            self.assertEqual(headers['Authorization'], 'Bearer ' + (CLAUDE_TOKEN if 'anthropic' in url else CODEX_TOKEN))
            self.assertEqual(timeout, 2)
        self.assertEqual([h.get('Anthropic-beta') for _, _, h, _ in fake.requests[:2]], ['oauth-2025-04-20'] * 2)
        self.assertEqual(fake.requests[2][2]['Chatgpt-account-id'], 'acct-1')
        # Never refreshed: the sources are byte-identical, and no token endpoint was asked.
        self.assertEqual([one.read_bytes() for one in sources], before)
        for word in ('credit', 'Extra', 'Oauth apps', 'uuid'):
            self.assertNotIn(word, out)

    def test_the_default_report_is_one_table_per_provider_one_row_per_login(self):
        """0JD (owner 2026-12-28): by default one table per provider, Claude first; each login one row: its email (never
        an organization), each returned window's remaining percentage, the weekly window's time left; no source path."""
        self.source('codex-a')
        self.source('claude-drift-3')
        code, out, err = run_main(self, self.providers())
        self.assertEqual(code, 0, out + err)
        # Owner 2026-12-28 (round 4): by default only the tables and the summary; where the root and configuration
        # came from is under --details.
        self.assertEqual(out.split('\n\n')[:-1], [
            'CLAUDE\n'
            'LOGIN           ACCOUNT             5-HOUR  WEEKLY  OPUS  FABLE  RESETS\n'
            'claude-drift-3  drift3@example.com  94%     20%     100%  62.5%  2d 4h 13m',
            'CODEX\n'
            'LOGIN    ACCOUNT            5-HOUR  WEEKLY  GPT-5.3-CODEX-SPARK 5-HOUR  OTHER_FEATURE WEEKLY  '
            'SHARED (FEATURE_A) 5-HOUR  SHARED (FEATURE_B) 5-HOUR  RESETS\n'
            'codex-a  codex@example.com  75%     10%     50%                         99%                   '
            '90%                        70%                        1d 0h 0m'])
        self.assertRegex(out.split('\n\n')[-1], r'^2 accounts, 0 failed, checked \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC\n$')
        for words in ('Drift Org', 'Personal', 'source ', 'read-only', 'saved login present', '[claude/', 'Report completed', 'SPEND', 'DOLLARS',
                      'broker root', 'broker contract', 'config', 'discovered'):
            self.assertNotIn(words, out)

    def test_a_login_that_cannot_be_read_shows_one_short_word_and_its_reason_only_under_details(self):
        """0JD: `expired` (the token's own expiry passed), `refused` (usage refused after the provider named the login),
        `undetermined` (anything else, a login that needs its fix included); every reason and fix only under --details."""
        import urllib.error
        self.source('claude-old', expires=1767225600)
        self.source('claude-x')
        self.source('codex-a')
        (self.broker / 'codex-empty').mkdir(parents=True)
        providers = self.providers(**{checks.CLAUDE_USAGE_URL: _refused(401), checks.CODEX_USAGE_URL: urllib.error.URLError(TimeoutError('timed out'))})
        code, out, err = run_main(self, providers)
        self.assertEqual(code, 1, out + err)
        claude, codex = out.split('\n\n')[:2]
        self.assertEqual(claude, 'CLAUDE\nLOGIN       ACCOUNT\n'
                                 'claude-old  -                   expired\nclaude-x    drift3@example.com  refused')
        self.assertEqual(codex, 'CODEX\nLOGIN        ACCOUNT\n'
                                'codex-a      codex@example.com  undetermined\ncodex-empty  -                  undetermined')
        self.assertRegex(out.split('\n\n')[-1], r'^4 accounts, 1 failed, checked .* UTC\n$')
        for reason in ('subscription', 'has expired', 'no answer within', 'HTTP', 'LOGIN REQUIRED', 'fix:', 'failed\n'):
            self.assertNotIn(reason, out)
        code, out, err = run_main(self, providers, '--details')
        for reason in ('subscription may have ended', 'the saved access token has expired', 'usage: unknown: no answer within 2 seconds',
                       '  LOGIN REQUIRED (no saved login); fix: `'):
            self.assertIn(reason, out)
        self.assertNotIn('\nCLAUDE\n', out)
        # Exactness: only a 401 after the login was named is `refused`; a 403, a 401 before it (review r1 item 7: the
        # token's own expiry has not passed) and an answer with no usable percentage (item 9) are `undetermined`.
        for answers, row in (({checks.CLAUDE_USAGE_URL: _refused(403)}, 'claude-x    drift3@example.com  undetermined'),
                             ({checks.CLAUDE_USAGE_URL: {'five_hour': {'utilization': None, 'resets_at': None}}},
                              'claude-x    drift3@example.com  undetermined'),
                             ({checks.CLAUDE_PROFILE_URL: _refused(401), checks.CLAUDE_USAGE_URL: _refused(401)}, 'claude-x    -        undetermined')):
            with self.subTest(row=row):
                self.assertIn('\n' + row + '\n', run_main(self, self.providers(**answers))[1])

    def test_the_table_shows_a_window_column_only_when_some_row_has_it(self):
        """0JD: one renderer; a login lacking a window shows `-`, a row with a word spans the numbers, RESETS is the
        weekly window's time left (`-` without one)."""
        def window(remaining, reset=None, minutes=10080):
            return {'remaining': remaining, 'reset': reset, 'minutes': minutes, 'reason': 'reported'}
        rows = [('a', {'account': 'a@example.com', 'observed': 0, 'word': None,
                       'windows': {'session': window(80, 60, 300), 'weekly': window(50, 5*86400 + 14*3600 + 38*60 + 30)}}),
                ('bb', {'account': None, 'observed': 0, 'word': None,
                        'windows': {'session': window(12.5, 60, 300), 'fable weekly': window(None)}}),
                ('c', {'account': None, 'observed': None, 'word': 'undetermined', 'windows': {}})]
        # Owner 2026-12-28 (round 4): a column no row fills (`fable weekly`, returned without a percentage) is hidden.
        self.assertEqual(checks.provider_table('claude', rows), [
            'CLAUDE',
            'LOGIN  ACCOUNT        5-HOUR  WEEKLY  RESETS',
            'a      a@example.com  80%     50%     5d 14h 38m',
            'bb     -              12.5%   -       -',
            'c      -              undetermined'])
        self.assertEqual(checks.provider_table('codex', rows[2:]), ['CODEX', 'LOGIN  ACCOUNT', 'c      -        undetermined'])
        # Review r1 EDGEs: names differing only in case keep their own columns (and, r2, their own case in the header,
        # so the two headers differ); widths are display cells (a wide character takes two).
        rows = [('w', {'account': '日本@example.com', 'observed': 0, 'word': None,
                       'windows': {'Shared weekly': window(10), 'shared weekly': window(20)}})]
        self.assertEqual(checks.provider_table('codex', rows), [
            'CODEX', 'LOGIN  ACCOUNT           Shared weekly  shared weekly',
            'w      日本@example.com  10%            20%'])

    def test_the_real_usage_answer_shape_reads_its_per_model_limits_and_never_a_breakdown_or_dollars(self):
        """Owner 2026-12-28 (round 4), from a real usage answer's shape: per-model windows are `limits[]`'s
        `weekly_scoped` entries, named after the model (`percent` is used); `weekly_all` is the one WEEKLY; the
        per-surface `seven_day_breakdown`, unknown kinds and groups, and every dollar field are never shown."""
        self.source('claude-x')
        week = self.at(5*86400 + 14*3600 + 38*60)
        usage = {'five_hour': None, 'seven_day': {'utilization': 69.0, 'resets_at': week}, 'seven_day_opus': None, 'seven_day_sonnet': None,
                 'seven_day_breakdown': {'rows': [{'display_name': 'Claude Code', 'percent': 100, 'percent_of_limit': 69},
                                                  {'display_name': 'Chats', 'percent': 0, 'percent_of_limit': 0}]},
                 'limits': [{'group': 'weekly', 'kind': 'weekly_all', 'percent': 69, 'resets_at': week, 'scope': None},
                            {'group': 'weekly', 'kind': 'weekly_scoped', 'percent': 100, 'resets_at': week,
                             'scope': {'model': {'display_name': 'Fable', 'id': None}, 'surface': None}, 'scope_key': 'fable', 'severity': 'critical'},
                            {'group': 'weekly', 'kind': 'weekly_other', 'percent': 5, 'resets_at': week,
                             'scope': {'model': {'display_name': 'Other', 'id': None}}},
                            {'group': 'daily', 'kind': 'weekly_scoped', 'percent': 5, 'resets_at': week,
                             'scope': {'model': {'display_name': 'Daily', 'id': None}}}],
                 'extra_usage': {'is_enabled': False, 'disabled_reason': 'out_of_credits', 'monthly_limit': 2000, 'used_credits': 0.0,
                                 'currency': 'USD', 'decimal_places': 2},
                 'unrelated': None}
        providers = self.providers(**{checks.CLAUDE_USAGE_URL: usage})
        code, out, err = run_main(self, providers)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.split('\n\n')[0], 'CLAUDE\nLOGIN     ACCOUNT             WEEKLY  FABLE  RESETS\n'
                                                'claude-x  drift3@example.com  31%     0%     5d 14h 38m')
        code, out, err = self.run_checks(providers)
        self.assertIn('  Weekly: 31% remaining; resets in 5d 14h 38m\n  Fable: 0% remaining; resets in 5d 14h 38m\n\n', out)
        for words in ('BREAKDOWN', 'reakdown', 'Other', 'Daily', 'extra', 'credit', 'out_of_credits', 'USD', '2000', 'per-model'):
            self.assertNotIn(words, out)

    def test_only_allow_listed_windows_and_filled_columns_show(self):
        """Copilot 2026-12-28 round 5 (class rule): windows are an allow-list, so an unknown or monetary key is never a
        window, even with a utilization; a column no row fills is hidden, RESETS included."""
        self.source('claude-x')
        usage = {'five_hour': {'utilization': 40, 'resets_at': None}, 'seven_day': {'utilization': 10, 'resets_at': None},
                 'seven_day_spend_dollars': {'utilization': 20, 'resets_at': self.at(86400)},
                 'monthly_dollars': {'utilization': 5}, 'future_window': {'utilization': 1, 'resets_at': self.at(3600)}}
        providers = self.providers(**{checks.CLAUDE_USAGE_URL: usage})
        code, out, err = run_main(self, providers)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.split('\n\n')[0], 'CLAUDE\nLOGIN     ACCOUNT             5-HOUR  WEEKLY\n'
                                                'claude-x  drift3@example.com  60%     90%')
        code, out, err = self.run_checks(providers)
        self.assertIn('  Session: 60% remaining; reset not reported\n  Weekly: 90% remaining; reset not reported\n  per-model: not reported\n', out)
        for words in ('pend', 'ollar', 'uture', 'onthly', '80%', '95%', '99%'):
            self.assertNotIn(words, out)

    def test_an_incomplete_window_is_absent_for_its_row_never_an_aborted_report(self):
        """Copilot 2026-12-28 round 6 (review r5 item 9): `{"seven_day": {}}` (no utilization, no reset) and a Codex
        window without its fields are windows with nothing reported: absent from that row, the report still prints."""
        self.source('claude-x')
        self.source('codex-a')
        now = int(self.now)
        providers = self.providers(**{
            checks.CLAUDE_USAGE_URL: {'five_hour': {'utilization': 40, 'resets_at': self.at(3600)}, 'seven_day': {}},
            checks.CODEX_USAGE_URL: {'rate_limit': {'primary_window': {}, 'secondary_window': {
                'used_percent': 90, 'limit_window_seconds': 604800, 'reset_at': now + 86400 + 30}}}})
        code, out, err = run_main(self, providers)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.split('\n\n')[:2], ['CLAUDE\nLOGIN     ACCOUNT             5-HOUR\nclaude-x  drift3@example.com  60%',
                                                 'CODEX\nLOGIN    ACCOUNT            WEEKLY  RESETS\ncodex-a  codex@example.com  10%     1d 0h 0m'])
        self.assertRegex(out, r'\n2 accounts, 0 failed, checked ')
        code, out, err = self.run_checks(providers)
        self.assertEqual(code, 0, out + err)
        self.assertIn('  Session: 60% remaining; resets in 1h 0m\n  Weekly: remaining not reported; reset not reported\n', out)

    def test_weekly_all_is_the_weekly_window_and_the_identity_columns_always_show(self):
        """Copilot 2026-12-28 round 6 (review r5 items 1, 2, clarifications): `limits[]`'s `weekly_all` IS the WEEKLY
        window when `seven_day` is absent (the same window, on the allow-list); LOGIN and ACCOUNT are the fixed identity
        columns, shown with `-` when unknown -- hiding an unfilled column applies to the window columns and RESETS."""
        self.source('claude-x')
        week = self.at(5*86400 + 14*3600 + 38*60)
        providers = self.providers(**{checks.CLAUDE_PROFILE_URL: {},
                                      checks.CLAUDE_USAGE_URL: {'five_hour': None, 'limits': [
                                          {'group': 'weekly', 'kind': 'weekly_all', 'percent': 69, 'resets_at': week, 'scope': None}]}})
        code, out, err = run_main(self, providers)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.split('\n\n')[0], 'CLAUDE\nLOGIN     ACCOUNT  WEEKLY  RESETS\nclaude-x  -        31%     5d 14h 38m')

    def test_a_skipped_directory_prints_nothing_by_default(self):
        """Copilot 2026-12-28 round 5: by default stdout is the tables, the stagings line (only when there are some) and
        the summary; a skipped directory is said only under --details; nothing goes to stderr on a clean run."""
        self.source('claude-x')
        (self.broker / 'mystery').mkdir()
        code, out, err = run_main(self, self.providers())
        self.assertEqual((code, err), (0, ''), out + err)
        self.assertTrue(out.startswith('CLAUDE\n'), out)
        for words in ('mystery', 'skipped', 'stagings', 'broker'):
            self.assertNotIn(words, out)
        self.assertIn("skipped broker source 'mystery'", run_main(self, self.providers(), '--details')[1])
        (self.broker / '.login-claude-y-abc').mkdir(mode=0o700)
        out = run_main(self, self.providers())[1]
        self.assertTrue(out.startswith('1 unfinished login stagings under ~/.config/baton/broker (leftovers of interrupted logins)\n\nCLAUDE\n'), out)

    def test_a_home_and_a_broker_login_of_one_name_are_told_apart(self):
        """Owner 2026-12-28 (round 4): an interactive home and a broker login both named `claude-aggati` are two rows;
        the home's is `claude-aggati (home)`."""
        place = self.source('claude-aggati')
        home = self.home / 'claude-aggati'
        home.mkdir(mode=0o700)
        (home / place.name).write_bytes(place.read_bytes())
        (home / place.name).chmod(0o600)
        config = self.home / 'accounts.json'
        config.write_text(json.dumps({'accounts': [{'provider': 'claude', 'label': 'claude-aggati', 'home': str(home)}]}))
        code, out, err = run_main(self, self.providers(), '--config', str(config))
        self.assertEqual(code, 0, out + err)
        rows = out.split('\n\n')[0].split('\n')
        self.assertEqual([row.split('  ')[0] for row in rows[2:]], ['claude-aggati (home)', 'claude-aggati'])
        self.assertRegex(out, r'\n2 accounts, 0 failed, checked ')

    def test_the_tables_render_with_the_standard_library_alone(self):
        """Review r2 item 1: the recipe runs plain `python3`, so a machine whose dependencies only `just setup`
        installed still renders the tables: with site-packages off (`-S`), the tool imports and draws a table with
        wide characters, and no third-party module is loaded."""
        script = ('import sys\nsys.path.insert(0, sys.argv[1])\nfrom tools import provider_checks\n'
                  'print(provider_checks.provider_table("claude", [("w", {"account": "日本@example.com", "observed": 0, "word": None,'
                  ' "windows": {"weekly": {"remaining": 50, "reset": 86430, "minutes": 10080, "reason": "reported"}}})]))\n'
                  'third = sorted(name for name in ("jsonschema", "yaml", "requests") if name in sys.modules)\n'
                  'try:\n    import jsonschema\nexcept ImportError:\n    print("no jsonschema", third)\n')
        result = subprocess.run([sys.executable, '-S', '-B', '-c', script, str(ROOT)], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "['CLAUDE', 'LOGIN  ACCOUNT           WEEKLY  RESETS', 'w      日本@example.com  50%     1d 0h 0m']\n"
                                        "no jsonschema []\n")

    def test_a_401_is_a_token_mid_refresh_never_a_failure(self):
        self.source('claude-x')
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_PROFILE_URL: _refused(401), checks.CLAUDE_USAGE_URL: _refused(401)}))
        self.assertEqual(code, 0, out + err)
        self.assertIn('  saved login present\n  account: unknown: token refreshing, retry later\n'
                      '  usage: unknown: token refreshing, retry later\n\n1 accounts, 0 failed', out)
        # Exactness: only a 401 is a token mid-refresh; a near miss says what the provider answered.
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_PROFILE_URL: _refused(403), checks.CLAUDE_USAGE_URL: _refused(429)}))
        self.assertEqual(code, 0, out + err)
        self.assertIn('  account: unknown: the provider answered HTTP 403\n  usage: unknown: the provider answered HTTP 429\n', out)
        self.assertNotIn('refreshing', out)

    def test_a_usage_401_of_an_account_the_provider_names_is_a_refusal_not_a_refresh(self):
        """Owner 2026-12-28: the account is named (Claude's profile answered; Codex's id token) but usage is refused:
        the subscription may have ended, with the command that confirms it. The token's own expiry is not passed."""
        self.source('claude-x')
        self.source('codex-y')
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_USAGE_URL: _refused(401), checks.CODEX_USAGE_URL: _refused(401)}))
        self.assertEqual(code, 0, out + err)
        for name, who in (('claude-x', 'drift3@example.com | Drift Org'), ('codex-y', 'codex@example.com | Personal')):
            self.assertIn(f'  account: {who}\n  usage: refused by the provider (HTTP 401) -- the subscription may have ended; '
                          f"Template, not runnable as shown; first replace <instance.json>: `baton-v12-stack account check {name} "
                          f"--instance '<instance.json>'` to confirm\n", out)
        self.assertNotIn('refreshing', out)
        self.assertNotIn('expired', out)

    def test_a_usage_401_after_an_identification_that_failed_stays_unknown(self):
        """Review r5 item 2: only a SUCCESSFUL identification makes a usage 401 a refusal of the account."""
        import urllib.error
        self.source('claude-x')
        for profile in (urllib.error.URLError(TimeoutError('timed out')), _refused(403), {}):
            with self.subTest(profile=repr(profile)):
                code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_PROFILE_URL: profile, checks.CLAUDE_USAGE_URL: _refused(401)}))
                self.assertEqual(code, 0, out + err)
                self.assertIn('\n  usage: unknown: token refreshing, retry later\n', out)
                self.assertNotIn('subscription', out)

    def test_every_returned_window_is_shown_spent_and_unreported_ones_too(self):
        """Owner 2026-12-28: every window the usage answer returns, one line each; a spent one has 0% left."""
        self.source('claude-x')
        usage = {'five_hour': {'utilization': 12, 'resets_at': self.at(3600)}, 'seven_day': {'utilization': 69, 'resets_at': self.at(86400)},
                 'limits': [{'group': 'weekly', 'kind': 'weekly_scoped', 'percent': percent, 'resets_at': reset,
                             'scope': {'model': {'display_name': name, 'id': None}}}
                            for name, percent, reset in (('Omelette', 100.0, self.at(5*86400)), ('Opus', 104.5, self.at(5*86400)),
                                                         ('Sonnet', None, None))],
                 'seven_day_cowork': None}
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_USAGE_URL: usage}))
        self.assertIn('  Session: 88% remaining; resets in 1h 0m\n  Weekly: 31% remaining; resets in 1d 0h 0m\n'
                      '  Omelette: 0% remaining; resets in 5d 0h 0m\n  Opus: 0% remaining; resets in 5d 0h 0m\n'
                      '  Sonnet: remaining not reported; reset not reported\n\n', out)
        self.assertNotIn('per-model', out)
        usage = {'five_hour': {'utilization': 12, 'resets_at': self.at(3600)}, 'seven_day': {'utilization': 69, 'resets_at': self.at(86400)},
                 'seven_day_opus': None}
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_USAGE_URL: usage}))
        self.assertIn('  Weekly: 31% remaining; resets in 1d 0h 0m\n  per-model: not reported\n\n', out)
        # Review r5 item 1: an all-null answer keeps the per-model fallback too.
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_USAGE_URL: {'five_hour': None, 'seven_day': None, 'seven_day_opus': None}}))
        self.assertIn('  account: drift3@example.com | Drift Org\n  usage: unknown: the provider reports no usable window\n'
                      '  per-model: not reported\n\n', out)

    def test_login_stagings_are_no_sources_and_say_one_line(self):
        """Owner 2026-12-28: `.login-*` directories are a login's staging: never listed or skipped by name."""
        self.source('claude-x')
        for name in ('.login-claude-x-abc123', '.login-codex-y-def456'):
            staging = self.broker / name
            staging.mkdir(mode=0o700)
            (staging / '.credentials.json').write_text('{}')
        code, out, err = self.run_checks(self.providers())
        self.assertEqual(code, 0, out + err)
        self.assertIn('2 unfinished login stagings under ~/.config/baton/broker (leftovers of interrupted logins)\n', out)
        self.assertIn('no config: discovered 1 broker sources', out)
        self.assertNotIn("skipped broker source '.login", out)
        self.assertNotIn('[claude/.login', out)

    def test_a_timeout_or_unreadable_answer_is_unknown_with_its_reason(self):
        import urllib.error
        self.source('claude-x')
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_PROFILE_URL: urllib.error.URLError(TimeoutError('timed out')),
                                                           checks.CLAUDE_USAGE_URL: TimeoutError('timed out')}))
        self.assertEqual(code, 0, out + err)
        self.assertIn('  account: unknown: no answer within 2 seconds\n  usage: unknown: no answer within 2 seconds\n', out)
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_PROFILE_URL: urllib.error.URLError(OSError('SECRET refused')),
                                                           checks.CLAUDE_USAGE_URL: b'SECRET not json'}))
        self.assertIn('  account: unknown: the provider could not be reached\n  usage: unknown: the provider answer is not a JSON object\n', out)
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_PROFILE_URL: {}, checks.CLAUDE_USAGE_URL: {'five_hour': {'utilization': 'SECRET'}}}))
        # A window the endpoint returned is shown even with an unusable percentage (owner 2026-12-28).
        self.assertIn('  account: unknown: the provider names no account\n  Session: remaining not reported; reset not reported\n'
                      '  per-model: not reported\n', out)

    def test_codex_without_a_readable_identity_or_usage_is_unknown_with_the_reason(self):
        self.source('codex-a', id_claims='not-a-jwt-SECRET')
        code, out, err = self.run_checks(self.providers(**{checks.CODEX_USAGE_URL: {'rate_limit': None}}))
        self.assertEqual(code, 0, out + err)
        self.assertIn('  saved login present\n  account: unknown: the saved id token is not a readable JWT\n'
                      '  usage: unknown: the provider reports no usable window\n', out)

    def test_codex_identity_reads_the_profile_email_and_never_calls_a_plan_an_organization(self):
        self.source('codex-a', id_claims={'https://api.openai.com/profile': {'email': 'fallback@example.com'},
                                          'https://api.openai.com/auth': {'chatgpt_plan_type': 'pro'}})
        code, out, err = self.run_checks(self.providers())
        self.assertIn('  account: fallback@example.com | organization not reported\n', out)
        self.assertNotIn('pro', out.split('account:')[1].split('\n')[0])

    def test_of_several_unmarked_organizations_none_is_named(self):
        auth = {'organizations': [{'title': 'One'}, {'title': 'Two'}]}
        self.source('codex-a', id_claims={'email': 'a@example.com', 'https://api.openai.com/auth': auth})
        self.assertIn('  account: a@example.com | organization not reported\n', self.run_checks(self.providers())[1])
        shutil.rmtree(self.broker / 'codex-a')
        self.source('codex-a', id_claims={'email': 'a@example.com', 'https://api.openai.com/auth': {'organizations': [{'title': 'Only'}]}})
        self.assertIn('  account: a@example.com | Only\n', self.run_checks(self.providers())[1])

    def test_an_answer_echoing_the_token_is_never_printed(self):
        self.source('claude-x')
        code, out, err = self.run_checks(self.providers(**{checks.CLAUDE_PROFILE_URL: {'account': {'email': 'a@example.com'},
                                                                                       'organization': {'name': 'org ' + CLAUDE_TOKEN}}}))
        self.assertEqual(code, 0, out + err)
        self.assertIn('  account: unknown: the provider answer echoes the token\n', out)

    def test_a_reset_passing_while_the_answer_travels_is_stale(self):
        """The usage sample is observed when its answer arrives, not before the requests."""
        self.source('claude-x')
        clock = [self.now]
        answers = {checks.CLAUDE_PROFILE_URL: {'account': {'email': 'a@example.com'}},
                   checks.CLAUDE_USAGE_URL: {'five_hour': {'utilization': 10, 'resets_at': self.at(60)}}}
        fake = FakeProviders(answers)
        def slow(request, timeout):
            clock[0] += 120
            return fake(request, timeout)
        with patch('time.time', lambda: clock[0]):
            code, out, err = self.run_checks(slow)
        self.assertIn('  Session: remaining not reported; reset time passed\n', out)

    def test_an_expired_token_asks_nothing_and_a_missing_login_only_its_fix(self):
        self.source('claude-old', expires=1767225600)
        (self.broker / 'codex-empty').mkdir(parents=True)
        fake = self.providers()
        code, out, err = self.run_checks(fake)
        self.assertEqual(code, 1, out + err)
        self.assertEqual(fake.requests, [])
        self.assertIn('  account: unknown: the saved access token has expired; its next use refreshes it\n', out)
        self.assertIn('[codex/codex-empty] source ~/.config/baton/broker/codex-empty (broker login, read-only)\n  LOGIN REQUIRED (no saved login); fix: `', out)
        self.assertNotIn('account: unknown: no saved login', out)

    def test_the_broker_module_hands_out_only_the_current_access_never_the_refresh_token(self):
        Account = checks.broker_accounts.Account
        claude, codex = (Account(self.source(name).parent) for name in ('claude-x', 'codex-x'))
        self.assertEqual(claude.access(self.now), (CLAUDE_TOKEN, None, None))
        found = codex.access(self.now)
        self.assertEqual((found.token, found.account_id), (CODEX_TOKEN, 'acct-1'))
        self.assertEqual(checks.broker_accounts.Access._fields, ('token', 'id_token', 'account_id'))
        self.assertNotIn('REFRESH', repr([claude.access(self.now), found]))
        self.assertIsNone(claude.access(4102444800))

    def test_resets_are_time_left_in_days_hours_and_minutes(self):
        for left, words in ((59*60, 'resets in 59m'), (59*60 + 59, 'resets in 59m'), (3600, 'resets in 1h 0m'),
                            (86400, 'resets in 1d 0h 0m'), (2*86400 + 4*3600 + 13*60, 'resets in 2d 4h 13m'),
                            (86400 + 5*60, 'resets in 1d 0h 5m'), (30, 'resets in under 1m'), (0, 'reset time passed'), (-5, 'reset time passed')):
            with self.subTest(left=left):
                self.assertEqual(checks.resets_in(1000000 + left, 1000000), words)

    def test_a_redirect_never_hands_the_token_to_another_host(self):
        import urllib.request
        handler = checks._NoRedirect()
        request = urllib.request.Request(checks.CLAUDE_USAGE_URL, headers={'Authorization': 'Bearer ' + CLAUDE_TOKEN})
        self.assertIsNone(handler.redirect_request(request, None, 302, 'Found', {}, 'https://elsewhere.invalid/'))

    def test_a_subprocess_run_reaches_no_provider_and_still_succeeds(self):
        """Through the real entry point the module's network guard refuses the endpoint: unknown, never a failure."""
        self.source('claude-x')
        env = dict(os.environ, PATH=os.environ['PATH'])
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'tools/provider_checks.py'), '--timeout', '2'],
                                env=env, cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith('CLAUDE\nLOGIN     ACCOUNT\nclaude-x  -        undetermined\n'), result.stdout)
        for secret in SECRETS:
            self.assertNotIn(secret, result.stdout + result.stderr)

if __name__=='__main__':unittest.main()
