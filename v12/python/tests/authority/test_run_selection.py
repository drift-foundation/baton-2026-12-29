"""S1 selection reads against real disposable Authority stores; no dispatch."""
import contextlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from baton_v12.authority import Authority, Refusal
from baton_v12.authority.catalog import _Owner


def setup_authority(path):
    authority_uuid = uuid4().hex
    owner = _Owner(authority_uuid, 'baton.slaw', 'principal:slaw', 1000, ('/source',))
    authority = Authority.create(str(path), authority_uuid=authority_uuid)
    authority.add_route_handler('impl', 'baton.claude')
    team, project = str(uuid4()), str(uuid4())
    authority.register_team(owner, team, 'Team', operation_id='team')
    authority.register_project(owner, project, 'Project', team, '/source', operation_id='project')
    capture = authority.capture_work(owner, project_uuid=project, source='/source', display_name='One item',
                                     objective='Keep acceptance unchanged', operation_id=str(uuid4()))
    return authority, owner, capture


def reserve(authority, owner, capture, job_id=None):
    operands = dict(capture=capture, source='/source', job_id=job_id or str(uuid4()), request_digest='sha256:' + 'a' * 64,
                    route='impl', producers=['baton.claude'], instance_id='/instance')
    return authority.reserve_work_job(owner, **operands), operands


class RunSelection(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name, 'authority.db')
        self.authority, self.owner, self.capture = setup_authority(self.path)
        self.addCleanup(self.authority.dispose)

    def test_parked_has_no_run_and_session_read_is_read_only(self):
        work = self.capture['work_id']
        expected = dict(work_id=work, revision=0, selected_job_id=None, acting_job_id=None,
                        satisfying_job_id=None, done_receipt=None, first_selection=None, history=[])
        self.assertEqual(self.authority.job_runs(work), expected)
        self.assertEqual(self.authority.session('baton.claude').job_runs(work), expected)
        with self.assertRaises(Refusal):
            self.authority.job_runs('0000000a-W999')

    def test_reserved_selected_is_separate_from_acting_and_first_replays(self):
        receipt, operands = reserve(self.authority, self.owner, self.capture)
        work, job = receipt['work_id'], receipt['job_id']
        before = self.authority.operation_record(receipt['operation_id'])
        selected = self.authority.job_runs(work)
        self.assertEqual(selected['selected_job_id'], job)
        self.assertIsNone(selected['acting_job_id'])
        self.assertEqual(selected['first_selection'], receipt)
        self.assertEqual(selected['history'][0]['receipt'], receipt)
        self.authority.activate_work_job(self.owner, receipt)
        self.assertEqual(self.authority.job_runs(work)['acting_job_id'], job)
        self.assertEqual(self.authority.reserve_work_job(self.owner, **operands), receipt)
        self.assertEqual(self.authority.operation_record(receipt['operation_id']), before)
        with self.assertRaises(Refusal):
            self.authority.reserve_work_job(self.owner, **dict(operands, job_id=str(uuid4())))
        with self.assertRaises(Refusal):
            self.authority.reserve_work_job(self.owner, **dict(operands, request_digest='changed'))
        self.authority.dispose()
        with Authority.open_readonly(str(self.path)) as reopened:
            self.assertEqual(reopened.job_runs(work)['first_selection'], receipt)
            self.assertEqual(reopened.work_selection(work)['selection'], receipt)

    def test_02I_activation_records_the_entry_the_conversion_derives(self):
        """01L S8: a live store and a converted one keep one history. Activation
        marks the first entry `activated`, which is what `original_entry` (the
        conversion's and the history-less read's derivation) makes of the same receipts."""
        from baton_v12.authority import run_selection
        receipt, _ = reserve(self.authority, self.owner, self.capture)
        work = receipt['work_id']
        self.assertEqual(self.authority.job_runs(work)['history'][0]['disposition'], 'reserved')
        activation = self.authority.activate_work_job(self.owner, receipt)
        live = self.authority.job_runs(work)['history']
        self.assertEqual([row['disposition'] for row in live], ['activated'])
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            derived = run_selection.original_entry(db, work)
            stored = dict(db.execute('SELECT * FROM work_run_history WHERE work_id=?', (work,)).fetchone())
        self.assertEqual(stored, derived)
        self.assertEqual(self.authority.activate_work_job(self.owner, receipt), activation)
        self.assertEqual(self.authority.job_runs(work)['history'], live)

    def test_original_start_replays_after_later_selection_without_reinterpretation(self):
        receipt, operands = reserve(self.authority, self.owner, self.capture)
        self.authority.activate_work_job(self.owner, receipt)
        # Synthetic later-slice fixture: S1 exposes no replacement mutation.
        successor = str(uuid4())
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT INTO work_run_history SELECT work_id,2,?,job_id,?,operands_digest,receipt_store,receipt,? FROM work_run_history',
                       (successor, 'replacement-fixture', 'pending'))
            db.execute('UPDATE work_run_state SET revision=2,selected_job_id=?', (successor,))
        self.assertEqual(self.authority.reserve_work_job(self.owner, **operands), receipt)
        current = self.authority.job_runs(receipt['work_id'])
        self.assertEqual(current['selected_job_id'], successor)
        self.assertEqual(current['acting_job_id'], receipt['job_id'])
        self.assertEqual(current['first_selection'], receipt)
        self.assertEqual([r['revision'] for r in current['history']], [1, 2])


class EarlierNominationAtItsOwnDirectory(unittest.TestCase):
    """Job 0EI slice 6a (DB-9 item 7): a nomination an earlier build committed -- its capture, its source and its
    instance named as that build named them (absolutely, the instance by its directory) -- is resumed by this build at
    the instance's own directory: the interrupted creation asks again and gets the committed selection back, its record
    unchanged. SIMULATED earlier build: the Authority read with no instance directory (`store_instance` None), so it
    names every place as given."""

    def test_an_interrupted_earlier_nomination_resumes_at_the_original_path(self):
        from unittest import mock
        from baton_v12 import instance_paths
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = str(Path(temp.name, 'instance'))
        Path(root, 'db').mkdir(parents=True)
        source = root + '/repo'
        authority_uuid = uuid4().hex
        owner = _Owner(authority_uuid, 'baton.slaw', 'principal:slaw', 1000, (source,))
        authority = Authority.create(str(Path(root, 'db', 'authority.sqlite3')), authority_uuid=authority_uuid)
        self.addCleanup(authority.dispose)
        operands = dict(source=source, job_id=str(uuid4()), request_digest='sha256:' + 'a' * 64, route='impl',
                        producers=['baton.claude'])
        with mock.patch.object(instance_paths, 'store_instance', lambda database: None):    # the earlier build
            authority.add_route_handler('impl', 'baton.claude')
            team, project = str(uuid4()), str(uuid4())
            authority.register_team(owner, team, 'Team', operation_id='team')
            authority.register_project(owner, project, 'Project', team, source, operation_id='project')
            capture = authority.capture_work(owner, project_uuid=project, source=source, display_name='One item',
                                             objective='Keep acceptance unchanged', operation_id=str(uuid4()))
            receipt = authority.reserve_work_job(owner, capture=capture, instance_id=root, **operands)
        self.assertEqual((capture['source'], receipt['source']), (source, source))
        before = authority.operation_record(receipt['operation_id'])
        # This build, as the resumed creation asks: the Work's capture as recorded, the instance by its Authority UUID.
        current = authority.work_capture(capture['work_id'])
        self.assertEqual(authority.reserve_work_job(owner, capture=current, instance_id=authority_uuid, **operands), receipt)
        self.assertEqual(authority.operation_record(receipt['operation_id']), before)
        # A changed request under the same Run is still refused.
        with self.assertRaises(Refusal):
            authority.reserve_work_job(owner, capture=current, instance_id=authority_uuid,
                                       **dict(operands, request_digest='sha256:' + 'b' * 64))

    def test_a_pending_earlier_recovery_association_is_admitted_at_the_original_path(self):
        """Its association, recorded pending by an earlier build, names the instance by its directory and the source
        absolutely; this build admits it there verbatim (the permit keeps it as recorded)."""
        from baton_v12.authority import drain
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = str(Path(temp.name, 'instance'))
        Path(root, 'db').mkdir(parents=True)
        source = root + '/repo'
        authority_uuid = uuid4().hex
        owner = _Owner(authority_uuid, 'baton.slaw', 'principal:slaw', 1000, (source,))
        authority = Authority.create(str(Path(root, 'db', 'authority.sqlite3')), authority_uuid=authority_uuid)
        self.addCleanup(authority.dispose)
        team, project = str(uuid4()), str(uuid4())
        authority.register_team(owner, team, 'Team', operation_id='team')
        authority.register_project(owner, project, 'Project', team, source, operation_id='project')
        association = dict(project_uuid=project, source=source, revision='c' * 40, authority_uuid=authority_uuid,
                           instance_id=root)
        work = authority.capture_work(owner, project_uuid=project, source=source, display_name='One item',
                                      objective='Recover', operation_id=str(uuid4()))['work_id']
        receipt = drain.recovery_permit(authority._core, owner=owner, instance_id=authority_uuid, job_id=str(uuid4()),
                                        work_id=work, operation_id='recover-1', request_digest='sha256:' + 'a' * 64,
                                        association=association)
        self.assertEqual(receipt['association'], association)
        # Another instance's association is still refused.
        with self.assertRaises(Refusal):
            drain.recovery_permit(authority._core, owner=owner, instance_id=authority_uuid, job_id=str(uuid4()),
                                  work_id=work, operation_id='recover-2',
                                  request_digest='sha256:' + 'a' * 64,
                                  association=dict(association, instance_id=root + '-elsewhere'))


def moved_earlier_instance(root, moved):
    """SIMULATED `instance export` -> `instance convert` -> `instance import --destination MOVED` of the instance
    directory ROOT an earlier build wrote (its stores closed): every record kept byte for byte, each store under ROOT/db
    given only the registered converter step's marker (`control_21.earlier_marker`: the destination ROOT), and the
    directory then at MOVED; nothing is left at ROOT."""
    from tools.convert_steps import control_21
    for place in sorted(Path(root, 'db').glob('*.sqlite3')):
        with contextlib.closing(sqlite3.connect(str(place))) as connection:
            control_21.earlier_marker(connection, None, {'destination': root})
            connection.commit()
    Path(moved).parent.mkdir(parents=True, exist_ok=True)
    os.rename(root, moved)


class EarlierNominationAtAnotherDirectory(unittest.TestCase):
    """Job 0HC (DB-9 item 7, the side mapping): the earlier build's nomination and pending recovery association of
    `EarlierNominationAtItsOwnDirectory`, with the instance then converted and imported at ANOTHER directory: each is
    resumed there through the converter's marker -- the old destination naming this instance, a place under it the
    same place here -- every record unchanged; another instance's association and a changed request still refuse."""

    def earlier(self):
        """An Authority an earlier build wrote at ROOT (SIMULATED: read with no instance directory), with its team,
        project and captured Work; (root, moved, authority_uuid, project, capture)."""
        from unittest import mock
        from baton_v12 import instance_paths
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root, moved = str(Path(temp.name, 'one', 'instance')), str(Path(temp.name, 'two', 'elsewhere'))
        Path(root, 'db').mkdir(parents=True)
        authority_uuid = uuid4().hex
        owner = _Owner(authority_uuid, 'baton.slaw', 'principal:slaw', 1000, (root + '/repo',))
        self.authority = Authority.create(str(Path(root, 'db', 'authority.sqlite3')), authority_uuid=authority_uuid)
        self.patch = mock.patch.object(instance_paths, 'store_instance', lambda database: None)   # the earlier build
        with self.patch:
            self.authority.add_route_handler('impl', 'baton.claude')
            team, project = str(uuid4()), str(uuid4())
            self.authority.register_team(owner, team, 'Team', operation_id='team')
            self.authority.register_project(owner, project, 'Project', team, root + '/repo', operation_id='project')
            capture = self.authority.capture_work(owner, project_uuid=project, source=root + '/repo',
                                                  display_name='One item', objective='Keep acceptance unchanged',
                                                  operation_id=str(uuid4()))
        return root, moved, authority_uuid, project, capture

    def moved(self, root, moved, authority_uuid):
        """The instance converted and imported at MOVED; the Authority reopened there and its owner's source."""
        self.authority.dispose()
        moved_earlier_instance(root, moved)
        self.authority = Authority.open(str(Path(moved, 'db', 'authority.sqlite3')))
        self.addCleanup(self.authority.dispose)
        return _Owner(authority_uuid, 'baton.slaw', 'principal:slaw', 1000, (moved + '/repo',))

    def test_an_interrupted_earlier_nomination_resumes_after_the_instance_moved(self):
        root, moved, authority_uuid, project, capture = self.earlier()
        operands = dict(job_id=str(uuid4()), request_digest='sha256:' + 'a' * 64, route='impl', producers=['baton.claude'])
        owner = _Owner(authority_uuid, 'baton.slaw', 'principal:slaw', 1000, (root + '/repo',))
        with self.patch:
            receipt = self.authority.reserve_work_job(owner, capture=capture, source=root + '/repo', instance_id=root,
                                                      **operands)
        self.assertEqual((capture['source'], receipt['source']), (root + '/repo', root + '/repo'))
        before = self.authority.operation_record(receipt['operation_id'])
        owner = self.moved(root, moved, authority_uuid)
        # This build, as the resumed creation asks there: the Work's capture as recorded (naming the old destination),
        # the instance's own source where it now is, the instance by its Authority UUID.
        current = self.authority.work_capture(capture['work_id'])
        self.assertEqual(current['source'], root + '/repo')
        # DB-1/DB-4 (review r1): the replay reads the marker on the store's own connection, never a file.
        from unittest import mock
        from baton_v12 import durable, instance_paths
        with mock.patch.object(instance_paths, '_marker', side_effect=AssertionError('a store file was opened')), \
                mock.patch.object(durable, 'file_mark', side_effect=AssertionError('a file was examined')):
            self.assertEqual(self.authority.reserve_work_job(owner, capture=current, source=moved + '/repo',
                                                             instance_id=authority_uuid, **operands), receipt)
        self.assertEqual(self.authority.operation_record(receipt['operation_id']), before)
        self.assertEqual(self.authority.joined_source(receipt['source']), moved + '/repo')
        # A changed request under the same Run, and the same request naming another source, are still refused.
        with self.assertRaises(Refusal):
            self.authority.reserve_work_job(owner, capture=current, source=moved + '/repo', instance_id=authority_uuid,
                                            **dict(operands, request_digest='sha256:' + 'b' * 64))
        with self.assertRaises(Refusal):
            self.authority.reserve_work_job(owner, capture=current, source=moved + '/other', instance_id=authority_uuid,
                                            **operands)

    def test_a_pre_drain_earlier_nomination_replays_after_the_instance_moved(self):
        """Review r1 EDGE: a selection committed before the drain (no instance operand) by an earlier build replays
        there too, compared as every replay is; a changed request is still refused."""
        root, moved, authority_uuid, project, capture = self.earlier()
        operands = dict(job_id=str(uuid4()), request_digest='sha256:' + 'a' * 64, route='impl', producers=['baton.claude'])
        owner = _Owner(authority_uuid, 'baton.slaw', 'principal:slaw', 1000, (root + '/repo',))
        with self.patch:
            receipt = self.authority.reserve_work_job(owner, capture=capture, source=root + '/repo', instance_id=root,
                                                      **operands)
        # SIMULATED: a build before the drain signed it with no instance operand (this API now always binds one).
        held = json.loads(self.authority.operation_record(receipt['operation_id'])['signature'])
        del held['operands']['instance_id']
        path = str(Path(root, 'db', 'authority.sqlite3'))
        self.authority.dispose()
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute('UPDATE operation SET signature = ? WHERE operation_id = ?',
                       (json.dumps(held, sort_keys=True, separators=(',', ':'), ensure_ascii=False), receipt['operation_id']))
            db.commit()
        self.authority = Authority.open(path)
        owner = self.moved(root, moved, authority_uuid)
        current = self.authority.work_capture(capture['work_id'])
        self.assertEqual(self.authority.reserve_work_job(owner, capture=current, source=moved + '/repo',
                                                         instance_id=authority_uuid, **operands), receipt)
        with self.assertRaises(Refusal):
            self.authority.reserve_work_job(owner, capture=current, source=moved + '/repo', instance_id=authority_uuid,
                                            **dict(operands, request_digest='sha256:' + 'b' * 64))

    def test_a_pending_earlier_recovery_association_is_admitted_after_the_instance_moved(self):
        from baton_v12.authority import drain
        root, moved, authority_uuid, project, capture = self.earlier()
        association = dict(project_uuid=project, source=root + '/repo', revision='c' * 40, authority_uuid=authority_uuid,
                           instance_id=root)
        owner = self.moved(root, moved, authority_uuid)
        asked = dict(owner=owner, instance_id=authority_uuid, job_id=str(uuid4()), work_id=capture['work_id'],
                     operation_id='recover-1', request_digest='sha256:' + 'a' * 64, association=association)
        receipt = drain.recovery_permit(self.authority._core, **asked)
        self.assertEqual(receipt['association'], association)                     # kept as recorded
        self.assertEqual(receipt['project_binding']['source'], 'repo')            # the new binding is logical
        self.assertEqual([one['job_id'] for one in self.authority.admission_permits(authority_uuid)], [asked['job_id']])
        self.assertEqual(drain.recovery_permit(self.authority._core, **asked), receipt)     # the same act replays
        # Another instance's association, and one naming a place outside the old destination, are still refused.
        for wrong in (dict(association, instance_id=root + '-elsewhere'), dict(association, source=root + '-elsewhere/repo')):
            with self.assertRaises(Refusal):
                drain.recovery_permit(self.authority._core, **dict(asked, job_id=str(uuid4()), operation_id='recover-2',
                                                                   association=wrong))


class ThisReleasesNominationMoves(unittest.TestCase):
    """Job 0EI slice 6a (rule A): a nomination this release makes of the instance's own repository keeps the source in
    its selection receipt exactly as it signs it -- relative to the instance -- so after the instance directory moves
    the receipt reads at the new place, agrees with the Job store's admission snapshot (which keeps the same relative
    source; `creation.project_source_of` compares them with `instance_paths.same`) and the same request replays."""

    def test_a_nomination_by_this_release_is_logical_and_reads_after_a_move(self):
        import shutil
        from baton_v12 import instance_paths
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root, moved = str(Path(temp.name, 'one', 'instance')), str(Path(temp.name, 'two', 'elsewhere'))
        Path(root, 'db').mkdir(parents=True)
        authority_uuid = uuid4().hex
        owner = _Owner(authority_uuid, 'baton.slaw', 'principal:slaw', 1000, (root + '/repo',))
        authority = Authority.create(str(Path(root, 'db', 'authority.sqlite3')), authority_uuid=authority_uuid)
        authority.add_route_handler('impl', 'baton.claude')
        team, project = str(uuid4()), str(uuid4())
        authority.register_team(owner, team, 'Team', operation_id='team')
        authority.register_project(owner, project, 'Project', team, root + '/repo', operation_id='project')
        capture = authority.capture_work(owner, project_uuid=project, source=root + '/repo', display_name='One item',
                                         objective='Keep acceptance unchanged', operation_id=str(uuid4()))
        operands = dict(job_id=str(uuid4()), request_digest='sha256:' + 'a' * 64, route='impl', producers=['baton.claude'])
        receipt = authority.reserve_work_job(owner, capture=capture, source=root + '/repo', instance_id=authority_uuid,
                                             **operands)
        self.assertEqual(receipt['source'], 'repo')                                 # as signed, never absolute
        self.assertEqual(authority.work_selection(capture['work_id'])['selection']['source'], 'repo')
        authority.dispose()
        shutil.copytree(str(Path(root).parent), str(Path(moved).parent))
        shutil.rmtree(str(Path(root).parent))
        Path(moved).parent.joinpath('instance').rename(moved)
        owner = _Owner(authority_uuid, 'baton.slaw', 'principal:slaw', 1000, (moved + '/repo',))
        authority = Authority.open(str(Path(moved, 'db', 'authority.sqlite3')))
        self.addCleanup(authority.dispose)
        selection = authority.work_selection(capture['work_id'])['selection']
        self.assertEqual(selection, receipt)
        self.assertEqual(authority.joined_source(selection['source']), moved + '/repo')
        # The Job store's snapshot keeps the same relative source: the two agree at the new place.
        self.assertTrue(instance_paths.same(moved, {'project_uuid': project, 'source': selection['source']},
                                            {'project_uuid': project, 'source': 'repo'}, 'project_source'))
        # The same request, as this release asks it at the new place, is the same act.
        current = authority.work_capture(capture['work_id'])
        self.assertEqual(authority.reserve_work_job(owner, capture=current, source=moved + '/repo',
                                                    instance_id=authority_uuid, **operands), receipt)
