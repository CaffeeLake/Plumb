"""Offline provider selection, quota isolation and capacity on a long-lived service."""

import json
import os
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from plumb.contracts.budget import Budget
from plumb.contracts.scheduling import SchedulingPolicy
from plumb.kernel import statuses
from plumb.kernel.admission import capacity_reason, record_claim, record_demand
from plumb.kernel.clock import ManualClock
from plumb.kernel.ledger import BudgetLedger
from plumb.kernel.records import Session, Task
from plumb.persistence.provider_cooldown import (
    COLLECTION, capacity_limit, quota_circuit_status, record_quota_exhaustion,
)
from plumb.runtime_config import apply_model_config, load_runtime_config
from plumb.service.facade import build_service


class ProviderPolicySwitchTests(TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))

    def _select(self, provider, *, d_limit=1):
        local = dict(base_url='http://127.0.0.1/v1', protocol='chat_completions', model='test', keyless=True)
        providers = {'a': {**local, 'max_inflight': 4}, 'default': {**local, 'max_inflight': 2},
                     'd': local if d_limit is None else {**local, 'max_inflight': d_limit}}
        config = {'models': {'default': provider, 'providers': providers}, 'scheduling': {'max_inflight': 4}}
        (self.root / 'plumb.json').write_text(json.dumps(config), encoding='utf-8')

    def _service(self, *, exported=True, demand=False, configured=True):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        if configured:
            self._select('a')
        os.environ.pop('PLUMB_CODEX_PROVIDER', None)
        config = load_runtime_config(self.root) if exported and configured else None
        if config:
            apply_model_config(config)
            self.assertEqual(os.environ['PLUMB_CODEX_PROVIDER'], 'a')
        service = build_service(
            db_path=self.root / 'plumb.db', evidence_root=self.root / 'evidence',
            executor=object(), mount=object(), product_id='demo', clock=ManualClock(100), runtime_config=config,
        )
        self.addCleanup(service.shutdown_worker)
        if configured and not exported:
            service._kernel.scheduling = service._scheduler.scheduling = SchedulingPolicy(4, 4, 4, 'a')
        store = service._store
        store.create_task(Task('task', 'demo', 'quota', 'local', 'simulation_only', status=statuses.PAUSED))
        store.save_budget('task', BudgetLedger(Budget(unlimited=True)).as_dict(), 0)
        if demand:
            record_demand(store, 'task', 'a', 90)
        return service

    def _exhaust(self, store, provider, source=None):
        record_quota_exhaustion(store, provider, now=95, until=500, reason='test', source_task_id=source)

    def test_continue_and_enqueue_clear_only_selected_provider(self):
        for exported, demand, target in product((True, False), (True, False), ('d', 'default')):
            with self.subTest(exported=exported, demand=demand, target=target):
                service = self._service(exported=exported, demand=demand)
                store = service._store
                self._exhaust(store, 'a', 'task')
                original = store._repo.load(COLLECTION, 'a')
                self._exhaust(store, target)
                self._select(target)
                self.assertEqual(service.effective_provider_id(), target)
                self.assertEqual(service.effective_provider_id('task'), target)
                status = service.continue_task('task')['scheduling']
                self.assertEqual(status['provider_id'], target)
                self.assertEqual(status['provider_max_inflight'], 1 if target == 'd' else 2)
                self.assertIsNone(quota_circuit_status(store, target, 100))
                self.assertEqual(store._repo.load(COLLECTION, 'a'), original)
                self._exhaust(store, target)
                service.enqueue('task')
                self.assertIsNone(quota_circuit_status(store, target, 100))
                self.assertEqual(store._repo.load(COLLECTION, 'a'), original)

    def test_explicit_default_keeps_single_anonymous_circuit(self):
        service = self._service(exported=False)
        self._exhaust(service._store, 'other')
        self._select('default')
        service.continue_task('task')
        self.assertEqual(quota_circuit_status(service._store, 'other', 100)['remaining_s'], 400)

    def test_clearing_the_workspace_selection_drops_the_exported_startup_provider(self):
        for replacement in ({'models': {}}, {'models': {'providers': {'a': {}}}}, {}, None):
            with self.subTest(replacement=replacement):
                service = self._service(demand=True)
                service._kernel.scheduling = SchedulingPolicy(4, 4, 1, 'a')
                path = self.root / 'plumb.json'
                if replacement is None:
                    path.unlink()
                else:
                    path.write_text(json.dumps(replacement), encoding='utf-8')
                self.assertEqual(load_runtime_config(self.root).scheduling_policy().provider_id, 'default')
                self.assertEqual(service.effective_provider_id(), 'default')
                self.assertEqual(service._kernel.effective_scheduling_policy('task'),
                                 SchedulingPolicy(4, 4, None, 'default'))
                self._exhaust(service._store, 'a')
                self._exhaust(service._store, 'default')
                service.continue_task('task')
                self.assertIsNone(quota_circuit_status(service._store, 'default', 100))
                self.assertIsNotNone(quota_circuit_status(service._store, 'a', 100))
                os.environ['PLUMB_CODEX_PROVIDER'] = 'override'
                self.assertEqual(service.effective_provider_id('task'), 'override')

    def test_only_an_unconfigured_workspace_recovers_a_single_anonymous_circuit(self):
        for empty_models in (True, False):
            with self.subTest(empty_models=empty_models):
                service = self._service(configured=False)
                if empty_models:
                    (self.root / 'plumb.json').write_text('{"models": {}}', encoding='utf-8')
                self._exhaust(service._store, 'other')
                service.continue_task('task')
                self.assertEqual(quota_circuit_status(service._store, 'other', 100) is not None, empty_models)

    def test_omitted_limit_inherits_global_policy_only_for_a_configured_provider(self):
        service = self._service()
        kernel, store = service._kernel, service._store
        kernel.scheduling = SchedulingPolicy(4, 3, 1, 'a')
        self._select('d', d_limit=None)
        policy = kernel.effective_scheduling_policy('task')
        self.assertEqual(policy, SchedulingPolicy(4, 3, None, 'd'))
        self.assertEqual(policy.task_capacity, 3)
        self.assertEqual(capacity_limit(store, policy), 4)
        store._repo.save(COLLECTION, 'd', {'adaptive_capacity': 2}, 0)
        self.assertEqual(capacity_limit(store, policy), 2)
        os.environ['PLUMB_CODEX_PROVIDER'] = 'other'
        self.assertEqual(kernel.effective_scheduling_policy('task'), SchedulingPolicy(4, 3, 1, 'other'))

    def test_selected_capacity_and_live_environment_override(self):
        service = self._service()
        store = service._store
        self._select('d')
        policy = service._kernel.effective_scheduling_policy('task')
        store.create_session(Session('occupied', '', 'task', 'lead', provider_id='d'))
        self.assertIn('provider session capacity (1/1)', capacity_reason(store, 'task', policy))
        os.environ['PLUMB_CODEX_PROVIDER'] = 'default'
        policy = service._kernel.effective_scheduling_policy('task')
        self.assertEqual(policy, SchedulingPolicy(4, 4, 2, 'default'))
        store._repo.save(COLLECTION, 'default', {'adaptive_capacity': 1, 'configured_capacity': 4}, 0)
        record_claim(store, 'task', 'default', 100, policy=policy)
        self.assertEqual(capacity_limit(store, policy), 1)
