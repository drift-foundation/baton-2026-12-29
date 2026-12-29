"""Offline input-to-review boundary: same validator used before owner admission."""

from tests.job_manager.fixtures import admitted_submit
import json
import unittest

from baton_v12.contracts import ContractRefusal, digest_of_bytes
from baton_v12.job_manager import manual_direction, stage_roles, templates


class ManualEvidence(unittest.TestCase):
    def setUp(self):
        self.candidate = dict(attempt_id='attempt-original', base='a' * 40, head='b' * 40, correction=None)
        self.document = dict(schema=manual_direction.SCHEMA, attempt_id='attempt-original',
            base='a' * 40, head='b' * 40, argv=['sh', 'verify.sh'], status=0,
            supplier='external verifier', context='offline exact candidate checkout', report='all required cases passed')
        self.actor = dict(participant='owner', principal='principal:owner', uid=1000, authority_uuid='fixture')

    def check(self, document=None, candidate=None):
        text = json.dumps(self.document if document is None else document)
        return manual_direction.verification(self.candidate if candidate is None else candidate,
            [dict(path='/retained/evidence.json', text=text, digest=digest_of_bytes(text.encode()))], actor=self.actor)

    def test_exact_candidate_and_supplier_are_bound_without_promoting_evidence(self):
        result = self.check()
        self.assertEqual(result['supplied_by'], self.actor)
        self.assertEqual(result['document'], self.document)
        self.assertIn('not adapter-observed', result['basis'])
        self.assertEqual(self.check(), result)

    def test_stale_or_foreign_candidate_and_attempt_refuse(self):
        for key, value in [('attempt_id', 'other'), ('base', 'c' * 40), ('head', 'c' * 40)]:
            with self.subTest(key=key), self.assertRaisesRegex(ContractRefusal, 'another attempt or candidate'):
                self.check(dict(self.document, **{key: value}))

    def test_digest_mismatch_refuses(self):
        with self.assertRaisesRegex(ContractRefusal, 'digest'):
            manual_direction.verification(self.candidate,
                [dict(text=json.dumps(self.document), digest='sha256:' + '0' * 64)], actor=self.actor)

    def test_failed_unknown_boolean_status_and_missing_command_refuse(self):
        for change in [dict(status=1), dict(status=None), dict(status=False), dict(argv=[]), dict(argv=['']),
                       dict(argv='sh verify.sh'), dict(supplier=''), dict(context=''), dict(report='')]:
            with self.subTest(change=change), self.assertRaises(ContractRefusal):
                self.check(dict(self.document, **change))

    def test_malformed_extra_and_unbound_input_refuse(self):
        for document in [{}, [], dict(self.document, verdict='accepted')]:
            with self.subTest(document=document), self.assertRaises(ContractRefusal):
                self.check(document)
        with self.assertRaises(ContractRefusal):
            self.check(candidate=dict(self.candidate, correction={'path': '/patch'}))
        with self.assertRaises(ContractRefusal):
            manual_direction.verification(self.candidate, [], actor=self.actor)

    def test_review_gate_requires_exact_selected_attempt_and_original_producer(self):
        stages = stage_roles.template_stages(templates.DESIGN_CODE_2)
        selection = dict(adoption={'checkpoint_id': 'cp'}, stage_kind='review', attempt_id='review-2', candidate=self.candidate)
        predecessor = dict(episode=dict(attempt_id='attempt-original'))
        def covers(selection=selection, attempt='review-2', predecessor=predecessor, gate='implementation'):
            return manual_direction.covers(selection, dict(attempt_id=attempt), predecessor, stages, gate)
        self.assertTrue(covers())
        self.assertFalse(covers(attempt='review-1'))
        self.assertFalse(covers(predecessor=dict(episode=dict(attempt_id='new-writer'))))
        self.assertFalse(covers(selection=dict(selection, adoption=None)))
        self.assertFalse(covers(predecessor=None))
        # ONLY THE DELIVERY REVIEW AND ITS DELIVERING PRODUCER, as before: design-code/2's design review and its
        # design gate are not adopted here.
        self.assertFalse(covers(selection=dict(selection, stage_kind='design-review'), gate='design'))
        self.assertFalse(covers(gate='design'))
        self.assertFalse(manual_direction.covers(selection, dict(attempt_id='review-2'), predecessor, (), 'implementation'))

    def test_review_gate_reads_the_frozen_records_not_the_stage_words(self):
        # 084C4 (review r1): a template whose review is keyed `design` and whose producer is keyed `draft`.
        stages = (dict(key='draft', name='Draft', role='writer', kind='produce', depends_on=(), workers='w'),
                  dict(key='design', name='Design', role='critic', kind='review', depends_on=('draft',), workers='w'))
        selection = dict(adoption={'checkpoint_id': 'cp'}, stage_kind='design', attempt_id='review-2', candidate=self.candidate)
        predecessor = dict(episode=dict(attempt_id='attempt-original'))
        self.assertTrue(manual_direction.covers(selection, dict(attempt_id='review-2'), predecessor, stages, 'draft'))
        self.assertFalse(manual_direction.covers(dict(selection, stage_kind='review'), dict(attempt_id='review-2'),
                                                 predecessor, stages, 'draft'))
        self.assertFalse(manual_direction.covers(selection, dict(attempt_id='review-2'), predecessor, stages,
                                                 'implementation'))


    def test_an_unreadable_adoption_keeps_the_gate_closed_and_says_why(self):
        # 084C4 (review r2 EDGE): the projection's adopted review gate, when the Job's frozen records were refused.
        from baton_v12.job_manager import projection
        selection = dict(adoption={'checkpoint_id': 'cp'}, stage_kind='review', attempt_id='review-2', candidate=self.candidate)
        review = dict(stage_id='job-a/review', job_id='job-a', kind='review',
                      depends_on=json.dumps([dict(job_id='job-a', kind='implementation')]))
        producer = dict(state='failed', episode=dict(attempt_id='attempt-original'))
        def gates(**entry):
            held = {'job-a/review': dict(dict(owner_starts=[selection], attempt=dict(attempt_id='review-2')), **entry),
                    'job-a/implementation': producer}
            return [one for one in projection.gates_of(review, held) if one['stage_id'] == 'job-a/implementation']
        [closed] = gates(frozen_stages=(), frozen_stages_refusal='a job template resolution needs schema')
        self.assertFalse(closed['open'])
        self.assertEqual(closed['state'], 'stage-records-unreadable: a job template resolution needs schema')
        [opened] = gates(frozen_stages=stage_roles.template_stages(templates.DESIGN_CODE_2), frozen_stages_refusal=None)
        self.assertTrue(opened['open'])
        self.assertEqual(opened['state'], 'failed')


class ProviderEligibility(unittest.TestCase):
    def test_real_pool_excludes_producer_alias_and_accepts_independent_provider(self):
        from tests.job_manager import fixtures, test_scheduling as scheduling
        from baton_v12.job_manager import scheduler, submit, submission
        case = scheduling.PoolCase()
        self.addCleanup(case.doCleanups)
        case.setUp()
        document = scheduling.pool()
        for worker in document['workers']:
            worker['provider'] = 'independent' if worker['worker_id'] == 'review-b' else 'producer'
        case.activate(document, scheduling.principals(document, {'baton.review-a': 'principal:impl-a'}))
        admitted_submit(case.jobs, fixtures.submission())
        producer = case.attempting(case.jobs)
        scheduler.reserve(case.jobs, producer)
        stage = next(row for row in submission.stages_of(case.jobs, 'job-a') if row['kind'] == 'review')
        allowed = manual_direction.provider_workers(case.jobs, stage, 'independent')
        self.assertEqual([w['worker_id'] for w in allowed], ['review-b'])
        # 084L3 (owner Round 12): the producer's alias (review-a, its principal) stays excluded; impl-b, another
        # worker of that provider, is independent and may review whatever its configured role.
        self.assertEqual([w['worker_id'] for w in manual_direction.provider_workers(case.jobs, stage, 'producer')],
                         ['impl-b'])
        with self.assertRaisesRegex(ContractRefusal, 'eligible independent worker'):
            manual_direction.provider_workers(case.jobs, stage, 'missing')

    def test_explicit_provider_reassignment_requires_settled_role_and_is_replayable(self):
        from tests.job_manager import fixtures, test_scheduling as scheduling
        from baton_v12.job_manager import scheduler, submit
        case = scheduling.PoolCase()
        self.addCleanup(case.doCleanups)
        case.setUp()
        document = scheduling.pool()
        for worker in document['workers']:
            worker['provider'] = worker['worker_id']
        case.activate(document)
        admitted_submit(case.jobs, fixtures.submission())
        stage = case.attempting(case.jobs, 'job-a/review')
        stage = fixtures.planned(case.jobs, stage)
        allocated = scheduler.reserve(case.jobs, stage)
        self.assertEqual(allocated['worker_id'], 'review-a')
        actor = dict(participant='owner', principal='principal:owner', uid=1000, authority_uuid=fixtures.UUID)
        with self.assertRaisesRegex(ContractRefusal, 'safe settlement'):
            manual_direction.nominate_provider(case.jobs, stage, 'review-b', operation='choose', actor=actor)
        scheduler.release(case.jobs, stage['attempt_id'], 'completed')
        manual_direction.nominate_provider(case.jobs, stage, 'review-b', operation='choose', actor=actor)
        self.assertEqual(scheduler.role_assignment(case.jobs, 'job-a', 'review')['worker_id'], 'review-b')
        manual_direction.nominate_provider(case.jobs, stage, 'review-b', operation='choose', actor=actor)
        receipt = case.jobs.operation_record('role.reassign:choose:provider')
        self.assertIsNotNone(receipt)

    def test_missing_pool_has_actionable_refusal(self):
        from tests.job_manager import test_scheduling as scheduling
        case = scheduling.PoolCase()
        self.addCleanup(case.doCleanups)
        case.setUp()
        with self.assertRaisesRegex(ContractRefusal, 'active worker pool'):
            manual_direction.provider_workers(case.jobs, {}, 'missing')


class ANominatedProviderIsReadOffTheOnePass(unittest.TestCase):
    """0CM (Drift 2026-12-25, split from 0BU): after an owner Start nominates a provider, the phase's outcome is read
    off the scheduler's ONE filter pass (`scheduler._eligible_workers`): its busy surviving worker is the ordinary
    capacity WAIT naming that worker and what it runs; a filter that removed every one of the provider's workers is a
    DECISION naming THAT filter -- the tier map, the frozen pin, the deployment's recorded exclusions -- and the
    Start's own eligibility (`provider_workers`) is the same pass, a single worker's image upgrade included.

    Real Job store, pool activation, reservations, role reassignment, episodes and status projection. The owner
    Start's admission is `test_owner_phase_start`'s; here its recorded nomination (`owner_phase_start.for_attempt`,
    the one fact the pass reads of it) is given, and `nominate_provider` moves the role as the Start does."""

    ACTOR = dict(participant='owner', principal='principal:owner', uid=1000)

    def setUp(self):
        from tests.job_manager import fixtures, test_scheduling as scheduling
        self.fixtures, self.scheduling = fixtures, scheduling
        self.case = scheduling.PoolCase()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.jobs = self.case.jobs

    def activate(self, *, claude_profile=None, catalog=None, upgrade=None, pin=None):
        """codex and claude implementation workers and a codex reviewer; CLAUDE_PROFILE replaces the claude worker's;
        PIN: the worker ids job-a's implementation is pinned to (rule B, DB-9 item 1)."""
        workers = [dict(self.scheduling.worker('impl-codex', 'implementation', 'baton.impl-codex', ['implementation']), provider='codex'),
                   dict(self.scheduling.worker('impl-claude', 'implementation', 'baton.impl-claude', ['implementation']), provider='claude'),
                   dict(self.scheduling.worker('review-codex', 'review', 'baton.review-codex', ['review']), provider='codex')]
        if claude_profile is not None:
            workers[1].update(claude_profile)
        document = self.scheduling.pool(workers=workers)
        if catalog is not None:
            document['catalog'] = catalog
        if upgrade is not None:
            document['stage_image_upgrades'] = upgrade
        self.case.activate(document)
        submitted = self.fixtures.submission()
        if pin is not None:
            submitted['jobs'][0]['stages'][0]['eligible_profiles'] = [dict(
                profile_name='reference', profile_digest=self.fixtures.PROFILE, worker_ids=pin)]
        admitted_submit(self.jobs, submitted)

    def implementation(self, job_id):
        return self.case.attempting(self.jobs, job_id + '/implementation')

    def nominated(self, provider):
        """The owner Start's recorded nomination for job-a's attempts."""
        from unittest import mock
        from baton_v12.job_manager import owner_phase_start
        return mock.patch.object(owner_phase_start, 'for_attempt',
                                 lambda store, job_id, attempt_id: dict(provider=provider) if job_id == 'job-a' else None)

    def phase(self, stage_id):
        return self.read(stage_id)[0]

    def read(self, stage_id):
        """The projected phase and what `job status` / the TUI say of its Job (`job_observation.job_view`)."""
        from baton_v12.job_manager import status
        from tools import job_observation
        document = status(self.jobs, self.fixtures.FakeOperations(), observed_at=self.fixtures.NOW)
        job = next(one for one in document['jobs'] if any(stage['stage_id'] == stage_id for stage in one['stages']))
        view = job_observation.job_view(document, job)
        position = next(one for one in view['phases'] if one['stage_id'] == stage_id).get('position')
        return next(one for one in job['stages'] if one['stage_id'] == stage_id), view, position

    ASTRA = {'model': 'gpt-6.3-astra', 'level': 'high', 'reported_identity': 'gpt-6.3-astra'}
    SONNET = {'model': 'claude-sonnet-5-5', 'level': 'medium', 'reported_identity': 'claude-sonnet-5-5'}

    def tiered(self, tier_map):
        """The catalog a generation freezes with TIER_MAP at start tier 1."""
        from baton_v12.job_manager import model_catalog
        catalog = model_catalog.load()
        catalog = dict(catalog, start_tier=1, release=dict(catalog.get('release', {}), version=2))
        return model_catalog.frozen(catalog, '/inst', tier_map)

    def tierless_claude(self):
        """A tier map with no claude entry at the Run's tier."""
        return self.tiered({'codex': {'1': self.ASTRA}})

    def started_on_claude(self, legacy=None):
        """job-a's implementation ran on codex under the deployment's exclusions for that attempt (it serves the Job
        on its bound worker only), job-b now holds the claude worker, and the owner's Start of a new attempt
        nominated claude, which moved the role there."""
        from baton_v12.job_manager import scheduler
        first = self.implementation('job-a')
        held = scheduler.reserve(self.jobs, first, excluded={'worker_ids': ['impl-claude', 'review-codex']},
                                 publish_exclusions=True)
        self.assertEqual(held['worker_id'], 'impl-codex')
        scheduler.release(self.jobs, first['attempt_id'], 'completed')
        busy = scheduler.reserve(self.jobs, self.implementation('job-b'), excluded={'worker_ids': ['impl-codex', 'review-codex']})
        self.assertEqual(busy['worker_id'], 'impl-claude')
        if legacy is not None:
            # A set as 12.14.9 recorded it for the first attempt: the stage's set with no attempt (`record_exclusions`
            # of an attempt-less stage), committed before the owner's Start opened the next episode.
            scheduler.record_exclusions(self.jobs, {'stage_id': first['stage_id']}, legacy)
            self.case.instants.append(self.fixtures.SOON)
        second = self.fixtures.successor(self.jobs, first)
        actor = dict(self.ACTOR, authority_uuid=self.fixtures.UUID)
        manual_direction.nominate_provider(self.jobs, second, 'claude', operation='start-claude', actor=actor)
        self.assertEqual(scheduler.role_assignment(self.jobs, 'job-a', 'implementation')['worker_id'], 'impl-claude')
        return first, second

    def test_a_busy_worker_of_the_nominated_provider_is_the_capacity_wait_naming_it_and_its_phase(self):
        from baton_v12.job_manager import scheduler
        self.activate()
        first, second = self.started_on_claude()
        with self.nominated('claude'):
            shown = self.phase('job-a/implementation')
            # The set the deployment recorded for the earlier attempt is not this attempt's.
            self.assertIsNone(scheduler.recorded_exclusions(self.jobs, second))
            self.assertIsNone(scheduler.admission_impossible(self.jobs, second))
            wait = scheduler.capacity_wait(self.jobs, second)
            self.assertEqual((wait['state'], wait['workers'], wait['bound']), ('WAITING', ['impl-claude'], 'impl-claude'))
        self.assertEqual(shown.get('admission_impossible'), None)
        [cause] = shown['capacity_wait']['causes']
        self.assertEqual((cause['worker_id'], cause['busy']['job_id'], cause['busy']['phase']),
                         ('impl-claude', 'job-b', 'implementation'))
        # Near miss: the earlier attempt's set applied to this attempt is the deployment's exclusion, named as such --
        # never "independence", never the nomination.
        excluded = {'worker_ids': ['impl-claude', 'review-codex']}
        with self.nominated('claude'):
            impossible = scheduler.admission_impossible(self.jobs, second, excluded)
        self.assertEqual((impossible['state'], impossible['filter']), ('DECISION', 'deployment-exclusion'))
        self.assertIn("serving deployment's recorded exclusions", impossible['cause'])
        self.assertIn('impl-claude', impossible['cause'])

    def test_the_deployments_exclusion_recorded_for_this_attempt_is_a_decision_naming_it(self):
        from baton_v12.job_manager import scheduler
        self.activate()
        first, second = self.started_on_claude()
        scheduler.record_exclusions(self.jobs, second, {'worker_ids': ['impl-claude']})
        with self.nominated('claude'):
            self.assertEqual(scheduler.recorded_exclusions(self.jobs, second), {'worker_ids': ['impl-claude']})
            self.assertIsNone(scheduler.capacity_wait(self.jobs, second))
            shown = self.phase('job-a/implementation')
        decision = shown['admission_impossible']
        self.assertEqual((decision['state'], decision['filter']), ('DECISION', 'deployment-exclusion'))
        self.assertNotIn('independen', decision['filter'])
        self.assertEqual(decision['fixes'], [scheduler._reassign_fix('implementation', 'impl-claude'), scheduler.CANCEL_FIX])
        with self.nominated('claude'):
            _, view, _ = self.read('job-a/implementation')
            # The reservation's refusal is the same decision, and never durable: the set moves with the binding.
            with self.assertRaises(ContractRefusal) as caught:
                scheduler.reserve(self.jobs, second, excluded={'worker_ids': ['impl-claude']})
        self.assertIn('never admitted: deployment excludes its workers', view['wait_reasons'])
        self.assertEqual(caught.exception.impossible['filter'], 'deployment-exclusion')
        self.assertFalse(caught.exception.durable)

    def test_an_earlier_builds_exclusion_record_names_no_attempt_and_is_not_applied(self):
        from baton_v12.job_manager import scheduler
        self.activate()
        first, second = self.started_on_claude(legacy={'worker_ids': ['impl-claude']})
        self.assertIsNone(scheduler.recorded_exclusions(self.jobs, second))
        with self.nominated('claude'):
            shown = self.phase('job-a/implementation')
        self.assertIsNone(shown.get('admission_impossible'))
        self.assertEqual(shown['capacity_wait']['causes'][0]['worker_id'], 'impl-claude')

    def test_an_earlier_builds_exclusion_record_of_the_pending_attempt_still_applies(self):
        """Review r2 EDGE: an attempt-less record committed while THIS attempt's episode was open is this attempt's."""
        from baton_v12.job_manager import scheduler
        self.activate()
        first, second = self.started_on_claude()
        self.case.instants.append(self.fixtures.LATER)
        scheduler.record_exclusions(self.jobs, {'stage_id': second['stage_id']}, {'worker_ids': ['impl-claude']})
        self.assertEqual(scheduler.recorded_exclusions(self.jobs, second), {'worker_ids': ['impl-claude']})
        with self.nominated('claude'):
            shown = self.phase('job-a/implementation')
        self.assertEqual(shown['admission_impossible']['filter'], 'deployment-exclusion')

    def test_one_status_read_runs_the_filter_pass_once_per_ready_phase(self):
        """Copilot rule (0CM r3): one request, one pass -- the WAIT, the pause reading and the DECISION all read it."""
        from unittest import mock
        from baton_v12.job_manager import scheduler
        self.activate(catalog=self.tierless_claude())
        stage = self.implementation('job-a')
        scheduler.record_exclusions(self.jobs, stage, {'worker_ids': ['impl-claude']})
        calls, run = [], scheduler._eligible_workers

        def traced(store, stage, *operands, **options):
            calls.append(stage['stage_id'])
            return run(store, stage, *operands, **options)
        with self.nominated('claude'), mock.patch.object(scheduler, '_eligible_workers', traced):
            shown = self.phase('job-a/implementation')
            del calls[:]
            with self.assertRaises(ContractRefusal):
                scheduler.reserve(self.jobs, stage, excluded={'worker_ids': ['impl-claude']})
            reserving = list(calls)
            del calls[:]
            self.read('job-a/implementation')
        # The phase's own pass once; a binding set's other slot (job-a's review) is another stage's facts, read once too.
        self.assertEqual(calls.count('job-a/implementation'), 1)
        self.assertEqual(sorted(reserving), ['job-a/implementation', 'job-a/review'])
        self.assertEqual(len(calls), len(set(calls)), calls)
        self.assertEqual(shown['admission_impossible']['filter'], 'cost-tier')

    def test_a_rebinding_tier_waits_for_the_busy_replacement_not_for_the_old_binding(self):
        """A binding the tier re-picks (`cost_tier.narrow`'s `rebind`, as an owner re-tiering gives) holds nothing:
        the real narrowing's answer, marked re-picked."""
        from unittest import mock
        from baton_v12.job_manager import cost_tier, scheduler
        self.activate()
        first, second = self.started_on_claude()
        narrow = cost_tier.narrow

        def rebinding(store, stage, eligible, **options):
            kept, tiering = narrow(store, stage, eligible, **options)
            return kept, dict(tiering or {}, rebind=True)
        with self.nominated('claude'), mock.patch.object(cost_tier, 'narrow', rebinding):
            wait = scheduler.capacity_wait(self.jobs, second)
            self.assertIsNone(scheduler.admission_impossible(self.jobs, second))
        # The ordinary capacity wait for the re-picked worker, never QUEUED and never held for the old binding.
        self.assertEqual((wait['state'], wait['workers']), ('WAITING', ['impl-claude']))
        self.assertNotIn('bound', wait)

    def test_a_missing_tier_map_entry_of_the_nominated_provider_is_a_decision_naming_the_tier_map(self):
        from baton_v12.job_manager import scheduler
        self.activate(catalog=self.tierless_claude())
        stage = self.implementation('job-a')
        self.assertIsNone(scheduler.admission_impossible(self.jobs, stage))  # codex maps the tier
        with self.nominated('claude'):
            self.assertIsNone(scheduler.capacity_wait(self.jobs, stage))
            shown = self.phase('job-a/implementation')
        decision = shown['admission_impossible']
        self.assertEqual((decision['state'], decision['filter']), ('DECISION', 'cost-tier'))
        self.assertIn('tier map', decision['cause'])
        self.assertIn('claude', decision['cause'])
        self.assertEqual(decision['fixes'][0], scheduler.SET_TIER_FIX)

    def test_the_tier_map_cause_survives_the_deployments_recorded_exclusion(self):
        """Review r1 item 2: the deployment excludes the claude worker because its eligibility reads the same tier
        map (`stage_execution._job_eligibility`); both reads -- status and the reservation -- still name the tier map."""
        from baton_v12.job_manager import scheduler
        self.activate(catalog=self.tierless_claude())
        stage = self.implementation('job-a')
        excluded = {'worker_ids': ['impl-claude']}
        scheduler.record_exclusions(self.jobs, stage, excluded)
        with self.nominated('claude'):
            shown = self.phase('job-a/implementation')
            with self.assertRaises(ContractRefusal) as caught:
                scheduler.reserve(self.jobs, stage, excluded=excluded)
        self.assertEqual(shown['admission_impossible']['filter'], 'cost-tier')
        self.assertIn('tier map', shown['admission_impossible']['cause'])
        self.assertEqual(caught.exception.impossible['filter'], 'cost-tier')

    def test_a_nominated_providers_worker_its_pin_does_not_name_is_a_decision_naming_the_pin(self):
        from baton_v12.job_manager import scheduler
        self.activate(pin=['impl-codex'])
        stage = self.implementation('job-a')
        self.assertIsNone(scheduler.admission_impossible(self.jobs, stage))
        with self.nominated('claude'):
            shown = self.phase('job-a/implementation')
        decision = shown['admission_impossible']
        self.assertEqual((decision['state'], decision['filter']), ('DECISION', 'pin'))
        self.assertIn('of the nominated provider claude', decision['cause'])
        self.assertIn('(its pin to worker(s) impl-codex)', decision['cause'])
        with self.assertRaisesRegex(ContractRefusal, 'eligible independent worker'):
            manual_direction.provider_workers(self.jobs, stage, 'claude')
        # Near miss: a provider no worker runs is the nomination's own DECISION.
        with self.nominated('gemini'):
            self.assertEqual(scheduler.admission_impossible(self.jobs, stage)['filter'], 'nominated-provider')

    def test_a_single_worker_image_upgrade_keeps_the_nominated_worker_eligible_at_start(self):
        from baton_v12.job_manager import scheduler, submission
        upgraded = dict(profile_name='reference', profile_digest='sha256:' + '6' * 64)
        self.activate(claude_profile=upgraded, upgrade={'job-a/implementation': dict(
            worker_id='impl-claude', kind='implementation', original_name='reference',
            original_digest=self.fixtures.PROFILE)})
        row = next(one for one in submission.stages_of(self.jobs, 'job-a') if one['kind'] == 'implementation')
        self.assertEqual([w['worker_id'] for w in manual_direction.provider_workers(self.jobs, row, 'claude')],
                         ['impl-claude'])
        stage = self.implementation('job-a')
        with self.nominated('claude'):
            self.assertIsNone(scheduler.admission_impossible(self.jobs, stage))
            self.assertEqual(scheduler.reserve(self.jobs, stage)['worker_id'], 'impl-claude')

    def test_a_nominated_worker_bound_to_review_this_run_is_named_as_its_reviewer(self):
        from baton_v12.job_manager import scheduler
        self.activate()
        review = self.fixtures.planned(self.jobs, self.case.attempting(self.jobs, 'job-a/review'))
        held = scheduler.reserve(self.jobs, review, excluded={'worker_ids': ['impl-codex', 'review-codex']})
        self.assertEqual(held['worker_id'], 'impl-claude')
        with self.nominated('claude'):
            decision = scheduler.admission_impossible(self.jobs, self.implementation('job-a'))
        self.assertEqual(decision['filter'], 'independence')
        self.assertIn('reviews this Run', decision['cause'])
        self.assertNotIn('produced', decision['cause'])

    def test_a_bound_reviewer_the_deployment_excludes_is_rebound_to_the_surviving_one(self):
        """Owner 2026-12-25 (review r3 item 4): the deployment's exclusions filter the chain BEFORE the tier map
        decides the binding: bound claude reviewer A excluded and claude reviewer B surviving is a rebind to B -- B
        free is reserved, B busy is the capacity WAIT, never a DECISION."""
        from baton_v12.job_manager import scheduler
        workers = [dict(self.scheduling.worker('impl-codex', 'implementation', 'baton.impl-codex', ['implementation']), provider='codex'),
                   dict(self.scheduling.worker('review-a', 'review', 'baton.review-a', ['review']), provider='claude'),
                   dict(self.scheduling.worker('review-b', 'review', 'baton.review-b', ['review']), provider='claude')]
        document = self.scheduling.pool(workers=workers)
        document['catalog'] = self.tiered({'claude': {'1': self.SONNET}, 'codex': {'1': self.ASTRA}})
        self.case.activate(document)
        admitted_submit(self.jobs, self.fixtures.submission())
        producer = self.implementation('job-a')
        self.assertEqual(scheduler.reserve(self.jobs, producer, excluded={'worker_ids': ['review-a', 'review-b']})['worker_id'], 'impl-codex')
        first = self.fixtures.planned(self.jobs, self.case.attempting(self.jobs, 'job-a/review'))
        self.assertEqual(scheduler.reserve(self.jobs, first, excluded={'worker_ids': ['review-b']})['worker_id'], 'review-a')
        scheduler.release(self.jobs, first['attempt_id'], 'completed')
        review = self.fixtures.planned(self.jobs, self.fixtures.successor(self.jobs, first))
        excluded = {'worker_ids': ['review-a']}
        _, _, eligible, _, tiering = scheduler._eligible_workers(self.jobs, review, excluded)
        self.assertEqual(([w['worker_id'] for w in eligible], tiering['rebind']), (['review-b'], True))
        scheduler.record_exclusions(self.jobs, review, excluded)
        # B busy (any worker serves any stage): the ordinary capacity wait for it, never a DECISION.
        busy = scheduler.reserve(self.jobs, self.implementation('job-b'), excluded={'worker_ids': ['impl-codex', 'review-a']})
        self.assertEqual(busy['worker_id'], 'review-b')
        self.assertIsNone(scheduler.admission_impossible(self.jobs, review))
        wait = scheduler.capacity_wait(self.jobs, review)
        self.assertEqual((wait['state'], wait['workers']), ('WAITING', ['review-b']))
        self.assertIsNone(self.phase('job-a/review').get('admission_impossible'))
        # B free: the reservation rebinds the role to B.
        scheduler.release(self.jobs, busy['assignment_id'], 'completed')
        self.assertIsNone(scheduler.admission_impossible(self.jobs, review))
        self.assertEqual(scheduler.reserve(self.jobs, review, excluded=excluded)['worker_id'], 'review-b')
        self.assertEqual(scheduler.role_assignment(self.jobs, 'job-a', 'review')['worker_id'], 'review-b')
