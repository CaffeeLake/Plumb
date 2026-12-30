"""Pause preserves task authorization; explicit stop continues to revoke it."""

from plumb.kernel import statuses
from plumb.kernel.execution import finish_stopped_task
from plumb.kernel.store import Stored
from plumb.kernel.pause import pause_request
from plumb.service.recovery import _operator_stopped
from plumb.service.scheduler import REQUESTS, dispatch_needs_settlement, task_dispatch_lock
from plumb.persistence.environment_state import invalidate
from plumb.persistence.source_runtime import RuntimeBusy
from plumb.kernel.replacement_failures import (
    continue_failed_work, materialize_operator_research_replacements,
    materialize_runtime_replacements,
)
from plumb.kernel.runtime_failures import PENDING_RETRY_WAIT_KINDS
from plumb.kernel.runtime_recovery import (
    _deduplicate_auto_verify_work_orders,
    _reconcile_quota_circuits,
    recover_startup_failures,
)
from plumb.workflow.conductor.planning_status import continue_planning


class TaskControls:
    def _has_orphaned_running_execution(self, task_id: str) -> bool:
        """Return True iff task has inflight sessions or active dispatch rows with no live coordinator holding task_dispatch_lock."""
        has_inflight = any(s.record.task_id == task_id for s in self._store.list_inflight_sessions())
        has_active_dispatch = any(
            row.get('status') in ('running', 'pausing', 'cancelling')
            for _id, row, _rev in self._scheduler._requests(self._store, task_id)
        )
        if not has_inflight and not has_active_dispatch:
            return False
        try:
            with task_dispatch_lock(self._store, task_id):
                return True
        except RuntimeBusy:
            return False

    def re_review(self, task_id, review_work_order_id, *, reason):
        from plumb.kernel.exit_review_recovery import request_review_correction

        self._require_task(task_id)
        return request_review_correction(self._store, self._ids, task_id,
                                         review_work_order_id, reason)

    def pause(self, task_id, *, source='service', error_type=None):
        from plumb.service.environment_changes import should_invalidate_environment_on_control

        reconcile_pending = getattr(getattr(self, '_scheduler', None), 'reconcile_pending', None)
        if callable(reconcile_pending):
            reconcile_pending(task_id=task_id)
        request = pause_request(task_id, source, self._kernel._clock.now(), error_type)
        task = self._require_task(task_id).record
        if task.status not in (statuses.RUNNING, statuses.PAUSING):
            return self.status(task_id)
        with self._store.transaction() as store:
            task = store.load_task(task_id)
            if task.record.status == statuses.RUNNING:
                store.append_decision(self._ids.mint('op'), request)
                store.save_task(Stored(task.record.with_status(statuses.PAUSING), task.revision))
                store.append_event(self._ids.mint('evt'), {
                    'kind': 'research_pause_requested', 'task_id': task_id,
                    'recorded_at': self._kernel._clock.now(), 'source': source,
                    'simulation': True})
                _pause_queued(store, task_id)
        pre_mutating = False
        try:
            pre_mutating = should_invalidate_environment_on_control(
                self._store, task_id, include_uncleaned_ops=False,
            )
        except Exception:
            pre_mutating = True
        self._scheduler.pause(task_id)
        if (
            any(s.record.task_id == task_id for s in self._store.list_inflight_sessions())
            and self._has_orphaned_running_execution(task_id)
        ):
            recovered = self.takeover(task_id, resume=False, enqueue_resume=False)
            return {**self.status(task_id), 'cleanup': {'cleanup_confirmed': recovered.get('cleanup_confirmed', False)}}
        cleanup = self._cleanup_resources(task_id, recover=False)
        post_unclean = True
        try:
            post_unclean = should_invalidate_environment_on_control(
                self._store, task_id, include_uncleaned_ops=True,
            )
        except Exception:
            post_unclean = True
        if pre_mutating or post_unclean or not cleanup.get('cleanup_confirmed', False):
            invalidate(self._store, self._ids, task_id, '任务暂停；恢复动态研究前需重新检查服务就绪。')
        with self._store.transaction() as store:
            if cleanup['cleanup_confirmed']:
                finish_stopped_task(store, task_id)
                from plumb.service.environment_hold_settlement import reconcile_paused_holds

                reconcile_paused_holds(store, self._ids, task_id)
            else:
                task = store.load_task(task_id)
                if task.record.status == statuses.PAUSED:
                    store.save_task(Stored(task.record.with_status(statuses.PAUSING), task.revision))
        return {**self.status(task_id), 'cleanup': cleanup}

    def _pending_dispatch_receipt(self, task_id):
        sched = getattr(self, '_scheduler', None)
        iter_fn = getattr(sched, '_iter_pending_finals', None)
        if not callable(iter_fn):
            return None
        for identifier, receipt in iter_fn(task_id=task_id):
            loaded = self._store._repo.load(REQUESTS, identifier)
            if loaded and loaded[0].get('task_id') == task_id and dispatch_needs_settlement(loaded[0]):
                return receipt
        return None

    def _has_pending_settlement_receipts_for_task(self, task_id: str) -> bool:
        if self._pending_dispatch_receipt(task_id):
            return True
        ev = getattr(self, '_evidence', None)
        if ev is not None and callable(getattr(ev, 'exists', None)):
            for sess in self._store.list_inflight_sessions():
                if sess.record.task_id == task_id and ev.exists(task_id, f'{sess.record.session_id}-process-settlement_busy'):
                    return True
        return False

    def continue_task(self, task_id):
        from plumb.contracts.i18n import tr

        reconcile_pending = getattr(getattr(self, '_scheduler', None), 'reconcile_pending', None)
        settled_finals = list(reconcile_pending(task_id=task_id) or ()) if callable(reconcile_pending) else []
        task = self._require_task(task_id).record
        self._require_execution_target(task_id)
        if _operator_stopped(self._store, task_id):
            raise ValueError(tr(
                '已通过 /stop 明确终止的任务不能复用原授权；请使用 /new 开启新研究。',
                'An explicitly stopped task cannot reuse its authorization; use /new.',
            ))
        if task.status == statuses.RUNNING:
            # A finished worker releases the lock before its receipt can be written.
            # Treating that request as orphaned would discard its recorded outcome.
            receipt = self._pending_dispatch_receipt(task_id)
            if receipt:
                reason = tr(
                    '调度回执仍待落库，请稍后重试 /continue。',
                    'Dispatch receipt still pending. Retry /continue shortly.',
                )
                raise ValueError(f"{receipt['dispatch_error']} {reason}" if receipt.get('dispatch_error') else reason)
        if task.status == statuses.PAUSING:
            self.takeover(task_id, resume=False, enqueue_resume=False)
            task = self._require_task(task_id).record
        if task.status in (statuses.BLOCKED, statuses.CANCELLING):
            # Executor cleanup failures also fence the task as cancelling. An explicit continue
            # must reconcile ownership first; the stop decision above still revokes authorization.
            recovered = self.takeover(task_id, resume=True, enqueue_resume=False)
            if not recovered['resumed']:
                raise ValueError(tr(
                    '任务清理回执尚未确认，继续操作保持暂停；请先确认实验环境状态。',
                    'Task cleanup is not confirmed; continuation remains stopped.',
                ))
        elif task.status == statuses.PAUSED:
            self._continue_paused(task_id)
        elif task.status == statuses.PAUSING:
            pending_ops = [
                row.get('operation_id')
                for _k, row, _r in self._store._repo.list_collection('lab_operations', task_id=task_id)
                if isinstance(row, dict) and row.get('cleanup_confirmed') is not True and row.get('operation_id')
            ]
            ops_joined = ', '.join(pending_ops[:3])
            op_hint = tr(f'（未确认操作：{ops_joined}）', f' (unconfirmed ops: {ops_joined})') if pending_ops else ''
            raise ValueError(tr(
                f'任务仍处于暂停清理核对阶段{op_hint}，远端清理回执尚未确认；'
                '请确认实验机 SSH 可达且残留进程已退出后再次执行 /continue。',
                f'Task is still verifying pause cleanup{op_hint} with unconfirmed remote cleanup receipts; '
                'ensure the lab host is reachable and lingering processes have exited before running /continue.',
            ))
        elif task.status == statuses.RUNNING and self._has_orphaned_running_execution(task_id):
            recovered = self.takeover(task_id, resume=True, enqueue_resume=False)
            if not recovered['resumed']:
                raise ValueError(tr(
                    '任务清理回执尚未确认，继续操作保持暂停；请先确认实验环境状态。',
                    'Task cleanup is not confirmed; continuation remains stopped.',
                ))
        elif task.status != statuses.RUNNING:
            settled_busy: list[str] = []
            if task.status in (statuses.COMPLETED, statuses.BUDGET_EXHAUSTED):
                if any(s.record.task_id == task_id for s in self._store.list_inflight_sessions()):
                    from plumb.kernel.attempt_execution import reconcile_settlement_busy_sessions

                    try:
                        with task_dispatch_lock(self._store, task_id):
                            settled_busy = list(reconcile_settlement_busy_sessions(self._kernel, task_id=task_id) or ())
                    except Exception:
                        settled_busy = []
                if settled_finals or settled_busy:
                    return {
                        **self.status(task_id),
                        'settlement_reconciled': True,
                        'reconciled_invocations': [
                            row['invocation_id']
                            for row in settled_finals
                            if isinstance(row, dict) and row.get('invocation_id')
                        ],
                        'runtime_replacements': [],
                        'research_replacements': [],
                        'material_rearmed': [],
                        'rebound_dependents': [],
                    }
                if self._has_pending_settlement_receipts_for_task(task_id):
                    raise ValueError(tr(
                        '本地状态库写锁仍处于繁忙状态，收尾回执暂未完成落库；锁释放后将自动补齐，也可稍后重试 /continue。',
                        'Local state DB write lock is still busy; pending finalization receipts could not be saved yet — retry /continue shortly once the lock clears.',
                    ))
            raise ValueError(tr(
                f'当前任务状态为 {task.status}，无法继续执行。',
                f'Task is {task.status}; continuation is not available.',
            ))
        runtime_replacements = ()
        research_replacements = ()
        rebound_dependents = ()
        material_rearmed = ()
        if self._record_control(task_id, 'approved'):
            with self._store.transaction() as store:
                if store.load_task(task_id).record.status == statuses.RUNNING and not _operator_stopped(store, task_id):
                    now = self._kernel._clock.now()
                    from plumb.persistence.provider_cooldown import _UNSET

                    cfg_pid = getattr(getattr(self._kernel, 'scheduling', None), 'provider_id', None)
                    base_ws = getattr(self._kernel, '_scheduling_ws_baseline', _UNSET)
                    base_env = getattr(self._kernel, '_scheduling_env_baseline', _UNSET)
                    _reconcile_quota_circuits(
                        store, task_id, now, explicit_resume=True, configured_provider_id=cfg_pid,
                        baseline_workspace_provider_id=base_ws, baseline_env_provider_id=base_env,
                    )
                    from plumb.kernel.work_replacement import (
                        reconcile_settled_env_work,
                        reconcile_settled_prober_micro_batches,
                    )

                    reconcile_settled_prober_micro_batches(store, self._ids, task_id)
                    reconcile_settled_env_work(store, self._ids, task_id)
                    _deduplicate_auto_verify_work_orders(store, task_id)
                    from plumb.kernel.material_input_state import reconcile_material_inputs

                    material_rearmed = reconcile_material_inputs(store, self._evidence, self._ids,
                        task_id, reason='Operator explicitly continued this material responsibility.')
                    continue_failed_work(store, self._ids, task_id, now)
                    runtime_replacements = materialize_runtime_replacements(
                        store, self._ids, task_id)
                    research_replacements = materialize_operator_research_replacements(
                        store, self._ids, task_id)
                    rebound_dependents = _rebind_replaced_dependents(store, self._ids, task_id)
                    from plumb.service.debug_expert import is_debug_expert_task
                    from plumb.workflow.conductor.planning_protocol import activate_protocol

                    if not is_debug_expert_task(store, task_id):
                        activate_protocol(store, self._ids, task_id, now)
                        continue_planning(store, self._ids, task_id, now)
        return {**self.status(task_id),
                'runtime_replacements': list(runtime_replacements),
                'research_replacements': list(research_replacements),
                'material_rearmed': list(material_rearmed),
                'rebound_dependents': list(rebound_dependents)}

    def _continue_paused(self, task_id):
        acquired = False
        try:
            with task_dispatch_lock(self._store, task_id):
                acquired = True
                self._continue_paused_locked(task_id)
        except RuntimeBusy:
            if acquired:
                raise
            from plumb.contracts.i18n import tr

            # Lock contention occurs before any recovery mutation; it is not a lost action outcome.
            raise ValueError(tr(
                '原研究协调器尚未退出，继续未执行；请稍后重新发送继续请求。',
                'Previous research coordinator has not exited yet; please retry /continue shortly.',
            )) from None

    def _continue_paused_locked(self, task_id):
        from plumb.contracts.i18n import tr

        reconcile_pending = getattr(getattr(self, '_scheduler', None), 'reconcile_pending', None)
        if callable(reconcile_pending):
            reconcile_pending(task_id=task_id, already_locked=True)
        with self._store.transaction() as store:
            task = store.load_task(task_id)
            if task.record.status != statuses.PAUSED or _operator_stopped(store, task_id):
                raise ValueError(tr(
                    '任务状态已发生变化，继续操作未执行。',
                    'Task state changed; continuation remains stopped.',
                ))
            if any(row.record.task_id == task_id for row in store.list_inflight_sessions()):
                raise ValueError(tr(
                    '任务清理回执尚未确认，继续操作保持暂停。',
                    'Task cleanup is not confirmed; continuation remains stopped.',
                ))
            resources = store._repo.list_collection('application_resources', task_id=task_id)
            if any(row['task_id'] == task_id and row.get('cleanup_confirmed') is not True
                   for _identifier, row, _revision in resources):
                raise ValueError(tr(
                    '应用资源清理回执尚未确认，继续操作保持暂停。',
                    'Task cleanup is not confirmed; continuation remains stopped.',
                ))
            lab = store._repo.list_collection('lab_operations', task_id=task_id)
            if any(row['task_id'] == task_id and row.get('cleanup_confirmed') is not True for _, row, _ in lab):
                raise ValueError(tr(
                    '实验节点清理回执尚未确认，继续操作保持暂停。',
                    'Laboratory cleanup is not confirmed; continuation remains stopped.',
                ))
            from plumb.kernel.attempt_execution import has_unreconciled_task_failure_cleanups

            if has_unreconciled_task_failure_cleanups(store, task_id):
                raise ValueError(tr(
                    '任务清理回执尚未确认，继续操作保持暂停。',
                    'Task cleanup is not confirmed; continuation remains stopped.',
                ))
            now = self._kernel._clock.now()
            from plumb.kernel.environment_dispatch import should_invalidate_environment_on_control
            from plumb.service.recovery import supersede_dormant_invocations

            if should_invalidate_environment_on_control(store, task_id, include_uncleaned_ops=True):
                invalidate(store, self._ids, task_id, '暂停恢复；继续动态研究前需重新检查服务就绪。')
                task = store.load_task(task_id) or task
            self._reconcile_preparations(store, task_id)
            from plumb.persistence.provider_cooldown import _UNSET

            cfg_pid = getattr(getattr(self._kernel, 'scheduling', None), 'provider_id', None)
            base_ws = getattr(self._kernel, '_scheduling_ws_baseline', _UNSET)
            base_env = getattr(self._kernel, '_scheduling_env_baseline', _UNSET)
            _reconcile_quota_circuits(
                store, task_id, now, explicit_resume=True, configured_provider_id=cfg_pid,
                baseline_workspace_provider_id=base_ws, baseline_env_provider_id=base_env,
            )
            _deduplicate_auto_verify_work_orders(store, task_id)
            store.save_task(Stored(task.record.with_status(statuses.RUNNING), task.revision))
            supersede_dormant_invocations(store, task_id)
            _requeue_paused(store, task_id)
            recover_startup_failures(
                store, self._evidence, task_id, now, explicit_resume=True,
                ids=self._ids, configured_provider_id=cfg_pid,
                baseline_workspace_provider_id=base_ws, baseline_env_provider_id=base_env,
            )
            from plumb.workflow.conductor.plan_correction import release_running_correction

            release_running_correction(store, task_id, only_dead_session=True)
            store.append_event(self._ids.mint('evt'), {
                'task_id': task_id, 'kind': 'recovery', 'resumed': True,
                'recorded_at': now,
                'cleanup_confirmed': True, 'reason': 'Continue the paused task.', 'simulation': True,
            })


def _pause_queued(store, task_id):
    for work in store.list_work_orders(task_id):
        if work.record.status in (statuses.PENDING, statuses.WAITING):
            store.save_work_order(Stored(work.record.with_status(statuses.PAUSED), work.revision))


def _requeue_paused(store, task_id):
    from dataclasses import replace
    from plumb.kernel.lab_admission import admission_blockers
    from plumb.kernel.runtime_failures import PENDING_QUEUE_WAIT_KINDS

    has_lab_blockers = bool(admission_blockers(store, task_id))
    for work in store.list_work_orders(task_id):
        if work.record.status == statuses.PAUSED:
            rec = work.record
            if rec.waiting_for == 'lab_cleanup' and not has_lab_blockers:
                rec = replace(rec, waiting_for='', wait_reason='')
            state = (
                statuses.WAITING
                if rec.waiting_for and rec.waiting_for not in PENDING_QUEUE_WAIT_KINDS
                else statuses.PENDING
            )
            store.save_work_order(Stored(rec.with_status(state), work.revision))


def _rebind_replaced_dependents(store, ids, task_id):
    """Rebind WAITING/PENDING downstream consumers whose depends_on referenced a replaced BLOCKED work order."""
    from dataclasses import replace
    from plumb.kernel.scheduling import refresh_dependencies
    from plumb.kernel.work_dependencies import dependency_problem
    from plumb.kernel.work_replacement import replacements

    raw_map = replacements(store, task_id)
    if not raw_map:
        return ()
    by_id = {row.record.work_order_id: row.record for row in store.list_work_orders(task_id)}
    leaf_map = {}
    for old_id in raw_map:
        cur, seen = old_id, set()
        while cur in raw_map and cur not in seen:
            seen.add(cur)
            cur = raw_map[cur]
        old_work, leaf_work = by_id.get(old_id), by_id.get(cur)
        if old_work and leaf_work and old_work.status == statuses.BLOCKED and leaf_work.status != statuses.BLOCKED:
            leaf_map[old_id] = cur
    if not leaf_map:
        return ()

    rebound = []
    for stored in store.list_work_orders(task_id):
        work = stored.record
        if work.exit_review_for or work.work_order_id in leaf_map:
            continue
        cascaded_block = (work.status == statuses.BLOCKED
                          and work.waiting_for == 'dependency_blocked'
                          and work.attempts == 0)
        if work.status not in (statuses.WAITING, statuses.PENDING) and not cascaded_block:
            continue
        pairs = [(dep, leaf_map[dep]) for dep in work.depends_on if dep in leaf_map]
        mat_changed = any(row.get('work_order_id') in leaf_map for row in work.material_dependencies)
        if not pairs and not mat_changed:
            continue
        new_depends = tuple(dict.fromkeys(leaf_map.get(dep, dep) for dep in work.depends_on))
        if dependency_problem(store, task_id, work.work_order_id, new_depends):
            continue
        new_mat_deps = tuple(
            {**row, 'work_order_id': leaf_map[row['work_order_id']]}
            if row.get('work_order_id') in leaf_map else row
            for row in work.material_dependencies
        )
        new_status = statuses.WAITING if cascaded_block else work.status
        new_waiting_for = 'dependency' if cascaded_block else work.waiting_for
        new_wait_reason = (
            f'Waiting for replacement work {", ".join(new_id for _, new_id in pairs)}.'
            if cascaded_block else work.wait_reason
        )
        updated = replace(
            work,
            status=new_status,
            waiting_for=new_waiting_for,
            wait_reason=new_wait_reason,
            depends_on=new_depends,
            material_dependencies=new_mat_deps,
            dependency_inputs=(),
        )
        store.save_work_order(Stored(updated, stored.revision))
        for old_id, new_id in pairs:
            successor = by_id.get(new_id)
            store.append_event(ids.mint('evt'), {
                'kind': 'work_dependency_rebound',
                'task_id': task_id,
                'work_order_id': work.work_order_id,
                'previous_work_order_id': old_id,
                'replacement_work_order_id': new_id,
                'reason': (successor.replacement_reason if successor and successor.replacement_reason
                           else 'Operator continuation rebound downstream dependency.'),
            })
        rebound.append(work.work_order_id)
    if rebound:
        refresh_dependencies(store, task_id)
    return tuple(rebound)
