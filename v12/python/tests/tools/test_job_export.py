"""Job 0DY S5 (owner Q8, 2026-12-26; DESIGN DEP-3a): `job export` and `job load` are retired.

Each refuses through the installed CLI, reading and writing nothing, with the whole-instance move as its exits
(`command_line.move_exits`): `instance export`, `instance convert` (only when a schema changed), `instance import`.
Deterministic: no instance is needed, nothing is read; no Docker, no provider.
"""
import os
import tempfile
import unittest

from baton_v12 import exits
from tools import command_errors, job_export
from tests.tools.test_instance_export import _cli


class TheRetiredVerbsNameTheMove(unittest.TestCase):

    def cli(self, *argv):
        return _cli(*argv)                                   # the one installed-CLI capture (review r1 K)

    def test_each_verb_refuses_naming_export_convert_and_import_and_touches_nothing(self):
        root = tempfile.mkdtemp(prefix='v12-retired-job-export-')
        self.addCleanup(os.rmdir, root)
        selector = os.path.join(root, 'instance.json')
        output = os.path.join(root, 'jobs.json')
        # Review r1 #5: each verb's whole former command line, as 12.14.13's INSTALL printed the load.
        for verb, argv in (('export', ('--instance', selector, '--output', output)),
                           ('load', ('--instance', selector, '--input', output, '--request-id', 'r', '--template',
                                     'design-code', '--project', 'pushcoin', '--json'))):
            with self.subTest(verb=verb):
                code, out, err = self.cli('job', verb, *argv)
                self.assertEqual((code, out), (2, ''), err)
                self.assertTrue(err.startswith('refused: `job ' + verb + '` is retired: an instance moves'), err)
                # Each exit printed whole, the export naming the typed instance (the invocation's selector).
                self.assertEqual(len(err.splitlines()[1:]), len(command_errors.exit_lines(job_export.refusal(verb))))
                self.assertIn('baton-v12-stack instance export --instance ' + selector + ' --output', err)
                self.assertIn('instance convert --input', err)
                self.assertIn('instance import --input', err)
                self.assertEqual(os.listdir(root), [])
                # Near miss: an option the verb never took is the ordinary one-line usage error, not the move.
                code, out, err = self.cli('job', verb, '--outputs', output)
                self.assertEqual((code, len(err.splitlines())), (2, 1), err)
                self.assertTrue(err.startswith('refused: unrecognized arguments: --outputs'), err)
                # Its help says it is retired.
                code, out, err = self.cli('job', verb, '--help')
                self.assertEqual(code, 0, err)
                self.assertIn('Retired', out)

    def test_its_exits_are_the_three_commands_in_order(self):
        found = exits.exits_of(job_export.refusal('export'))
        self.assertEqual([one['label'] for one in found], ['1. Export', '2. Convert', '3. Import'])
        self.assertEqual([one['command'][1:3] for one in found],
                         [['instance', 'export'], ['instance', 'convert'], ['instance', 'import']])
        self.assertEqual(found[0]['command'][-2:], ['--output', '<dump>'])
        self.assertEqual(found[1]['command'][-4:], ['--input', '<dump>', '--output', '<converted>'])
        self.assertEqual(found[2]['command'][-2:], ['--input', '<converted>'])
        # Near miss: no exit names a retired verb.
        self.assertFalse(any('job' in (one['command'] or [])[1:2] for one in found))


if __name__ == '__main__':
    unittest.main()
