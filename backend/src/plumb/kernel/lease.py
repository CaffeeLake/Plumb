"""Session lease: TTL + heartbeat + reaper (docs/02 §8 "租约 TTL + 心跳").

A dispatched session holds a lease. The lease has a TTL deadline; a live session renews it with a
heartbeat. If the deadline passes, the reaper fences dispatch. Only explicit recovery after
confirmed cleanup can release the slot or retry its work order. This is new
machinery — the old code had no lease at all ("restart is explicit"), but docs/02 §8 makes the
lease a first-class part of the Regime-B skeleton.

Time is the injected ``Clock`` (docs/02 §7), never ``time.time()`` inline, so the whole lease
lifecycle is deterministic under a ``ManualClock`` in tests.
"""

from plumb.kernel import statuses
from plumb.kernel.clock import Clock
from plumb.kernel.records import Session
from plumb.kernel.store import KernelStore, Stored

# A missed heartbeat freezes execution; it never proves process or resource cleanup.
DEFAULT_TTL_S = 300.0


class LeaseManager:
    """Grants, renews, releases, and reaps session leases against an injected clock."""

    def __init__(self, store: KernelStore, clock: Clock, ttl_s: float = DEFAULT_TTL_S,
                 *, evidence=None, cleanup_callback=None, metering: bool = True, ids=None):
        self._store = store
        self._clock = clock
        self._ttl_s = ttl_s
        self._evidence = evidence
        self._cleanup_callback = cleanup_callback
        self._metering = bool(metering)
        self._ids = ids

    def grant(self, session: Stored[Session], owner: str, *, store=None) -> Stored[Session]:
        """Attach a lease owned by ``owner`` with a TTL from now; the first beat is now."""
        now = self._clock.now()
        leased = session.record.with_lease(owner, now + self._ttl_s, now)
        target_store = store or self._store
        saved = target_store.save_session(Stored(leased, session.revision))
        if hasattr(target_store, 'record_session_heartbeat'):
            target_store.record_session_heartbeat(leased)
        return saved

    def heartbeat(self, session: Stored[Session], *, store=None) -> Stored[Session]:
        """Renew the lease into ``session_leases`` without bumping ``sessions`` CAS revision or UI dirty version."""
        now = self._clock.now()
        beaten = session.record.with_lease(
            session.record.lease_owner, now + self._ttl_s, now
        )
        target_store = store or self._store
        if hasattr(target_store, 'record_session_heartbeat'):
            target_store.record_session_heartbeat(beaten)
            return Stored(beaten, session.revision)
        return target_store.save_session(Stored(beaten, session.revision))

    def release(self, session: Stored[Session]) -> Stored[Session]:
        """Drop the lease on a finished session so the reaper never considers it."""
        return self._store.save_session(
            Stored(session.record.released(), session.revision)
        )

    def reap(self, task_id: str | None = None, *, evidence=None, cleanup_callback=None) -> list[str]:
        """Fence expired owners scoped to ``task_id`` when supplied (never locklessly cross-fence).

        When ``evidence`` is supplied, also probes local process cleanup receipts for expired
        sessions and sessions on ``CANCELLING``/``PAUSING`` tasks so dead sessions are reclaimed
        and stopped tasks converge cleanly instead of deadlocking in ``CANCELLING``.
        """
        active_evidence = evidence if evidence is not None else self._evidence
        active_cleanup = cleanup_callback if cleanup_callback is not None else self._cleanup_callback
        now = self._clock.now()
        if active_evidence is None:
            return self._reap_without_evidence(now, task_id=task_id)
        return self._reap_with_evidence(
            now, task_id=task_id, evidence=active_evidence, cleanup_callback=active_cleanup,
        )

    def _reap_without_evidence(self, now: float, *, task_id: str | None = None) -> list[str]:
        reclaimed: list[str] = []
        for session in self._store.list_inflight_sessions():
            if task_id is not None and session.record.task_id != task_id:
                continue
            with self._store.transaction() as store:
                current = store.load_session(session.record.session_id)
                if current is None or (task_id is not None and current.record.task_id != task_id):
                    continue
                task = store.load_task(current.record.task_id)
                if task is None or task.record.status in (statuses.CANCELLING, statuses.PAUSING):
                    continue  # Cleanup retains the slot and the operator's pause-versus-stop intent.
                deadline = current.record.lease_expires_at
                if (current.record.status == statuses.SESSION_RUNNING
                        and deadline is not None and now > deadline):
                    self._fence_expired(store, task, current)
        return reclaimed

    def _reap_with_evidence(self, now: float, *, task_id: str | None = None,
                            evidence=None, cleanup_callback=None) -> list[str]:
        from plumb.contracts.executor import SessionResult
        from plumb.executor.base import ExecutorError
        from plumb.kernel.admission import clear_lead_demand
        from plumb.kernel.agents import finish_agent
        from plumb.kernel.attempt_execution import (
            _has_uncleaned_session_external_ops,
            session_cleanup_confirmed_with_store,
            session_unconfirmed_cleanup_sources,
        )
        from plumb.kernel.execution import finish_stopped_task, recovered_session_usage, settle_session_usage
        from plumb.kernel.format_recovery import rearm_format_after_cleanup
        from plumb.kernel.runtime_failures import confirm_recovery_cleanup, record_failure, settle_failed_session
        from plumb.persistence.session_runtime import SessionRuntime
        from plumb.persistence.source_runtime import RuntimeBusy

        reclaimed: list[str] = []
        stopping_tasks: set[str] = set()
        if task_id is not None:
            loaded_task = self._store.load_task(task_id)
            if loaded_task is not None and loaded_task.record.status in (statuses.CANCELLING, statuses.PAUSING):
                stopping_tasks.add(task_id)
        else:
            for stopping_status in (statuses.CANCELLING, statuses.PAUSING):
                for tid, _row, _rev in self._store._repo.list_collection('tasks', status=stopping_status):
                    stopping_tasks.add(tid)

        for session in self._store.list_inflight_sessions():
            if task_id is not None and session.record.task_id != task_id:
                continue
            current = self._store.load_session(session.record.session_id)
            if current is None or current.record.status != statuses.SESSION_RUNNING:
                continue
            task = self._store.load_task(current.record.task_id)
            if task is None:
                continue
            task_stopping = task.record.status in (statuses.CANCELLING, statuses.PAUSING)
            deadline = current.record.lease_expires_at
            expired = deadline is not None and now > deadline
            if not expired and not task_stopping:
                continue
            if task_stopping:
                stopping_tasks.add(task.record.task_id)

            runtime = SessionRuntime(evidence, current.record.task_id, current.record.session_id)
            try:
                with runtime.lock():
                    lifecycle = runtime.lifecycle_receipt()
                    busy_receipt = runtime.read('settlement_busy')
                    result_receipt = runtime.read('result')
                    with self._store.transaction(label='lease.reap_session') as store:
                        fresh = store.load_session(current.record.session_id)
                        fresh_task = store.load_task(current.record.task_id)
                        if (fresh is None or fresh_task is None
                                or fresh.record.status != statuses.SESSION_RUNNING):
                            continue
                        fresh_stopping = fresh_task.record.status in (statuses.CANCELLING, statuses.PAUSING)
                        fresh_deadline = fresh.record.lease_expires_at
                        fresh_expired = fresh_deadline is not None and now > fresh_deadline
                        if not fresh_expired and not fresh_stopping:
                            continue
                        has_uncleaned_ext = _has_uncleaned_session_external_ops(
                            store, fresh.record.task_id, fresh.record.session_id,
                        )
                        # Only a rechecked expiry with no outstanding resources can establish
                        # that an unregistered legacy session never started. Charge that same observation.
                        if fresh_expired and not has_uncleaned_ext and lifecycle.get('basis') == 'legacy_unregistered':
                            lifecycle = runtime.lifecycle_receipt(legacy_expired=True)
                        local_clean_confirmed = lifecycle.get('cleanup_confirmed') is True
                        fail_unconfirmed, explicit_unconfirmed, _ = session_unconfirmed_cleanup_sources(
                            store, runtime, fresh.record.session_id,
                        )
                        if has_uncleaned_ext:
                            clean_confirmed = False
                        elif fail_unconfirmed or explicit_unconfirmed or not local_clean_confirmed:
                            clean_confirmed = session_cleanup_confirmed_with_store(
                                store,
                                evidence,
                                fresh.record.task_id,
                                fresh.record.session_id,
                                legacy_expired=fresh_expired,
                            )
                        else:
                            clean_confirmed = True
                        busy_already_settled = (
                            store._repo.load('runtime_failures', fresh.record.session_id) is not None
                            and store._repo.load('session_accounting', fresh.record.session_id) is not None
                        )
                        if isinstance(busy_receipt, dict) and not busy_already_settled:
                            from plumb.kernel.attempt_execution import settle_deferred_busy_session

                            busy_outcome = settle_deferred_busy_session(
                                store,
                                evidence,
                                session_id=fresh.record.session_id,
                                runtime=runtime,
                                busy_receipt=busy_receipt,
                                now=now,
                                ids=self._ids,
                                metering=self._metering,
                                cleanup_confirmed_override=(True if clean_confirmed else None),
                            )
                            released_now = bool(busy_outcome and busy_outcome.get('released'))
                            if released_now:
                                reclaimed.append(fresh.record.session_id)
                            if fresh_stopping or store.load_task(fresh.record.task_id).record.status in (
                                statuses.CANCELLING, statuses.PAUSING,
                            ):
                                stopping_tasks.add(fresh.record.task_id)
                            continue
                        if local_clean_confirmed and has_uncleaned_ext and not fresh_stopping:
                            from plumb.kernel.session_input import reconcile_submitted_session_inputs

                            reconcile_submitted_session_inputs(
                                store, runtime, fresh.record.session_id,
                                ids=self._ids, task_id=fresh.record.task_id, now=now,
                            )
                            fresh = store.load_session(fresh.record.session_id) or fresh
                            usage, elapsed, unstarted = recovered_session_usage(
                                result_receipt, lifecycle, fresh.record.role,
                            )
                            settle_session_usage(
                                store, fresh.record.session_id, fresh.record.task_id,
                                SessionResult(fresh.record.task_id, None, usage, stop_reason='executor_error'),
                                elapsed, metering=self._metering, unstarted=unstarted,
                            )
                            err = ExecutorError(
                                'Session lease expired with unconfirmed external resource cleanup.',
                                cleanup_confirmed=False,
                                diagnostics={'local_process_cleanup_confirmed': True},
                            )
                            fresh = store.load_session(fresh.record.session_id)
                            failure = record_failure(store, fresh.record, err, now)
                            settle_failed_session(store, fresh, err, failure, now=now)
                            if fresh.record.role == 'lead':
                                clear_lead_demand(store, fresh.record.task_id)
                            rearm_format_after_cleanup(
                                store, fresh.record, cleanup_confirmed=False,
                                diagnostics=err.diagnostics, evidence=evidence,
                            )
                            reclaimed.append(fresh.record.session_id)
                            if store.load_task(fresh.record.task_id).record.status in (
                                statuses.CANCELLING, statuses.PAUSING,
                            ):
                                stopping_tasks.add(fresh.record.task_id)
                            continue
                        if clean_confirmed or (
                            local_clean_confirmed and has_uncleaned_ext and not fail_unconfirmed and not explicit_unconfirmed
                        ):
                            from plumb.kernel.session_input import reconcile_submitted_session_inputs

                            reconcile_submitted_session_inputs(
                                store, runtime, fresh.record.session_id,
                                ids=self._ids, task_id=fresh.record.task_id, now=now,
                            )
                            fresh = store.load_session(fresh.record.session_id) or fresh
                            usage, elapsed, unstarted = recovered_session_usage(
                                result_receipt, lifecycle, fresh.record.role,
                            )
                            settle_session_usage(
                                store, fresh.record.session_id, fresh.record.task_id,
                                SessionResult(fresh.record.task_id, None, usage, stop_reason='interrupted'),
                                elapsed, metering=self._metering, unstarted=unstarted,
                            )
                            store.save_session(Stored(
                                fresh.record.with_status(statuses.SESSION_BLOCKED).released(),
                                fresh.revision,
                            ))
                            finish_agent(store, fresh.record.session_id)
                            if fresh.record.role == 'lead':
                                clear_lead_demand(store, fresh.record.task_id)
                            if clean_confirmed:
                                confirm_recovery_cleanup(store, fresh.record)
                            rearm_format_after_cleanup(
                                store, fresh.record, cleanup_confirmed=clean_confirmed, evidence=evidence,
                            )
                            work = (store.load_work_order(fresh.record.work_order_id)
                                    if fresh.record.work_order_id else None)
                            if work is not None and work.record.status == statuses.RUNNING:
                                if fresh_task.record.status == statuses.CANCELLING:
                                    wo_status = statuses.CANCELLED
                                elif fresh_task.record.status == statuses.PAUSING:
                                    wo_status = statuses.PAUSED
                                else:
                                    wo_status = statuses.BLOCKED
                                store.save_work_order(Stored(work.record.with_status(wo_status), work.revision))
                            decision_id = f'reaped-{fresh.record.session_id}'
                            if store._repo.load('decisions', decision_id) is None:
                                store.append_decision(decision_id, {
                                    'by': 'kernel',
                                    'task_id': fresh_task.record.task_id,
                                    'disposition': 'reclaimed',
                                    'session_id': fresh.record.session_id,
                                    'reason': lifecycle.get('reason') or 'Local process cleanup confirmed; session reclaimed.',
                                })
                            reclaimed.append(fresh.record.session_id)
                            if fresh_stopping:
                                stopping_tasks.add(fresh_task.record.task_id)
                        elif fresh_expired and not fresh_stopping:
                            self._fence_expired(store, fresh_task, fresh)
            except RuntimeBusy:
                if expired and not task_stopping:
                    with self._store.transaction() as store:
                        fresh = store.load_session(current.record.session_id)
                        fresh_task = store.load_task(current.record.task_id)
                        if (fresh is not None and fresh_task is not None
                                and fresh.record.status == statuses.SESSION_RUNNING
                                and fresh_task.record.status not in (statuses.CANCELLING, statuses.PAUSING)
                                and fresh.record.lease_expires_at is not None
                                and now > fresh.record.lease_expires_at):
                            self._fence_expired(store, fresh_task, fresh)

        for tid in sorted(stopping_tasks):
            loaded = self._store.load_task(tid)
            if loaded is None or loaded.record.status not in (statuses.CANCELLING, statuses.PAUSING):
                continue
            if any(s.record.task_id == tid for s in self._store.list_inflight_sessions()):
                continue
            if cleanup_callback is not None:
                has_uncleaned_lab = any(
                    isinstance(row, dict) and row.get('cleanup_confirmed') is not True
                    for _k, row, _rev in self._store._repo.list_collection('lab_operations', task_id=tid)
                )
                has_uncleaned_app = any(
                    isinstance(row, dict) and row.get('cleanup_confirmed') is not True
                    for _k, row, _rev in self._store._repo.list_collection('application_resources', task_id=tid)
                )
                if has_uncleaned_lab or has_uncleaned_app:
                    cleanup_callback(tid)
            with self._store.transaction() as store:
                finish_stopped_task(store, tid)

        return reclaimed

    @staticmethod
    def _fence_expired(store, task, current) -> None:
        store.save_task(Stored(task.record.with_status(statuses.CANCELLING), task.revision))
        decision_id = f'expired-{current.record.session_id}'
        if store._repo.load('decisions', decision_id) is None:
            store.append_decision(decision_id, {
                'by': 'kernel', 'task_id': task.record.task_id, 'disposition': 'blocked',
                'session_id': current.record.session_id,
                'reason': 'Session lease expired; execution cleanup is unconfirmed.',
            })
