"""Explicit takeover fences dispatch and resumes only after owned execution has stopped."""

import json
from pathlib import Path

from plumb.contracts.executor import SessionResult
from plumb.kernel import statuses
from plumb.kernel.agents import attempt_failures, finish_agent
from plumb.kernel.cleanup_confirmation import observe_legacy_cleanup
from plumb.kernel.clock import SystemClock
from plumb.kernel.execution import recovered_session_usage, settle_session_usage
from plumb.kernel.store import Stored
from plumb.kernel.runtime_recovery import recover_startup_failures
from plumb.kernel.runtime_failures import PENDING_QUEUE_WAIT_KINDS, confirm_recovery_cleanup
from plumb.kernel.work_replacement import replacements
from plumb.persistence.provider_cooldown import _UNSET
from plumb.persistence.session_runtime import SessionRuntime
from plumb.persistence.source_runtime import RuntimeBusy
from plumb.service.scheduler import task_dispatch_lock


def recover_task(*, store, evidence, ids, task_id, resume=False, cleanup_callback=None,
                 metering=True, max_attempts=3, experiment_runner=None, clock=None,
                 reconcile_callback=None, configured_provider_id=None,
                 baseline_workspace_provider_id=_UNSET, baseline_env_provider_id=_UNSET):
    task = store.load_task(task_id)
    if task is None:
        raise ValueError('Task does not exist.')
    if resume and _operator_stopped(store, task_id):
        raise ValueError('An explicitly stopped task cannot reuse its remaining authorization.')
    pre_fence_status = task.record.status
    sessions = [s.record for s in store.list_inflight_sessions() if s.record.task_id == task_id]
    _fence(store, ids, task_id)
    try:
        with task_dispatch_lock(store, task_id):
            if cleanup_callback:
                observe_legacy_cleanup(store, evidence, task_id)
            cleanup = cleanup_callback(task_id) if cleanup_callback else {'cleanup_confirmed': True}
            now = (clock or SystemClock()).now()
            receipts = [
                _recover_session(
                    store, evidence, s, cleanup, metering, max_attempts, now,
                    ids=ids, pre_fence_status=pre_fence_status, resume=resume,
                )
                for s in sessions
            ]
            return _finish(
                store, evidence, ids, task_id, resume, receipts, cleanup, max_attempts, now,
                reconcile_callback=reconcile_callback, configured_provider_id=configured_provider_id,
                baseline_workspace_provider_id=baseline_workspace_provider_id,
                baseline_env_provider_id=baseline_env_provider_id,
            )
    except RuntimeBusy as error:
        return _audit(store, evidence, ids, task_id, {
            'recovered': False, 'resumed': False, 'status': store.load_task(task_id).record.status,
            'reason': str(error), 'cleanup_confirmed': False,
        })


def _fence(store, ids, task_id):
    with store.transaction() as transaction:
        task = transaction.load_task(task_id)
        if task.record.status not in statuses.TERMINAL:
            state = (statuses.PAUSING if task.record.status in (statuses.PAUSING, statuses.PAUSED)
                     else statuses.CANCELLING)
            transaction.save_task(Stored(task.record.with_status(state), task.revision))
        transaction.append_decision(ids.mint('op'), {
            'by': 'operator', 'task_id': task_id, 'disposition': 'takeover_requested',
            'status_before': task.record.status,
            'reason': 'Fence original execution before checking resource ownership.',
        })


def _recover_session(
    store, evidence, session, cleanup, metering, max_attempts, now, *,
    ids=None, pre_fence_status=None, resume=False,
):
    from plumb.kernel.attempt_execution import (
        _has_uncleaned_session_external_ops,
        session_cleanup_confirmed_with_store,
        session_unconfirmed_cleanup_sources,
        settle_deferred_busy_session,
    )

    runtime = SessionRuntime(evidence, session.task_id, session.session_id)
    has_real_evidence = evidence is not None and callable(getattr(evidence, 'exists', None))
    try:
        with runtime.lock():
            current = store.load_session(session.session_id)
            fail_unconfirmed, explicit_unconfirmed, _ = session_unconfirmed_cleanup_sources(
                store, runtime if has_real_evidence else None, session.session_id,
            )
            has_uncleaned_own = _has_uncleaned_session_external_ops(
                store, session.task_id, session.session_id,
            )
            if current.record.status != statuses.SESSION_RUNNING:
                settled_clean = bool(cleanup.get('cleanup_confirmed', False)) and not has_uncleaned_own
                if settled_clean and (fail_unconfirmed or explicit_unconfirmed):
                    settled_clean = bool(
                        has_real_evidence
                        and session_cleanup_confirmed_with_store(store, evidence, session.task_id, session.session_id)
                    )
                return {
                    'session_id': session.session_id,
                    'cleanup_confirmed': settled_clean,
                    'reason': 'Settled.' if settled_clean else 'Settled with unconfirmed cleanup.',
                }
            expiry = current.record.lease_expires_at
            is_expired = expiry is not None and expiry < now
            receipt = (cleanup if session.role == 'deployment' else
                       runtime.cleanup_receipt(legacy_expired=is_expired))
            if has_uncleaned_own or not cleanup.get('cleanup_confirmed', False):
                receipt = {
                    **receipt,
                    'cleanup_confirmed': False,
                    **({'lab': cleanup['lab']} if cleanup.get('lab') else {}),
                }
            elif session.role != 'deployment' and (
                not receipt.get('cleanup_confirmed') or fail_unconfirmed or explicit_unconfirmed
            ):
                verified = bool(
                    has_real_evidence
                    and session_cleanup_confirmed_with_store(
                        store, evidence, session.task_id, session.session_id, legacy_expired=is_expired,
                    )
                )
                if verified:
                    receipt = {
                        **receipt,
                        'cleanup_confirmed': True,
                        'basis': (
                            'tracked_external_cleanup_reconciled'
                            if not receipt.get('cleanup_confirmed')
                            else receipt.get('basis')
                        ),
                    }
                else:
                    receipt = {
                        **receipt,
                        'cleanup_confirmed': False,
                        'basis': (
                            'failure_ledger_cleanup_unconfirmed'
                            if receipt.get('cleanup_confirmed')
                            else receipt.get('basis')
                        ),
                        'reason': (
                            'Recorded failure or runtime receipt cleanup remains unconfirmed.'
                            if receipt.get('cleanup_confirmed')
                            else receipt.get('reason')
                        ),
                    }
            busy_receipt = runtime.read('settlement_busy') if has_real_evidence else None
            if isinstance(busy_receipt, dict):
                if _operator_stopped(store, session.task_id):
                    eff_status = statuses.CANCELLING
                elif pre_fence_status in (statuses.PAUSING, statuses.PAUSED) and not resume:
                    eff_status = statuses.PAUSING
                else:
                    eff_status = statuses.RUNNING
                busy_outcome = settle_deferred_busy_session(
                    store,
                    evidence,
                    session_id=session.session_id,
                    runtime=runtime,
                    busy_receipt=busy_receipt,
                    now=now,
                    ids=ids,
                    metering=metering,
                    cleanup_confirmed_override=(True if receipt.get('cleanup_confirmed') is True else None),
                    effective_task_status=eff_status,
                    confirm_recovery=bool(receipt.get('cleanup_confirmed') is True),
                )
                if busy_outcome is not None:
                    if session.role == 'lead' and not resume:
                        _sync_lead_planning_fault_if_needed(
                            store, ids, session.task_id, session.session_id, busy_outcome.get('failure'), now,
                        )
                    if busy_outcome.get('cleanup_confirmed') is True:
                        receipt = {**receipt, 'cleanup_confirmed': True, 'accounting': busy_outcome['accounting']}
                    else:
                        receipt = {**receipt, 'cleanup_confirmed': False, 'accounting': busy_outcome['accounting']}
                    return {'session_id': session.session_id, **receipt}
            if receipt.get('cleanup_confirmed'):
                accounting = _settle(store, runtime, current, metering, max_attempts, now, lifecycle=receipt, ids=ids)
                receipt = {**receipt, 'accounting': accounting}
            return {'session_id': session.session_id, **receipt}
    except RuntimeBusy as error:
        return {'session_id': session.session_id, 'cleanup_confirmed': False, 'reason': str(error)}


def _sync_lead_planning_fault_if_needed(store, ids, task_id, session_id, failure, now) -> None:
    if not isinstance(failure, dict):
        return
    if failure.get('retry_at') is not None or failure.get('repository_busy_exhausted'):
        return
    from plumb.workflow.conductor.planning_status import blocked_problem, record_problem

    with store.transaction() as tx:
        if blocked_problem(tx, task_id) is None:
            kind = 'repository_busy' if failure.get('error_kind') == 'repository_busy' else 'execution_failed'
            record_problem(tx, ids, task_id, session_id, str(failure.get('reason') or ''), now, kind=kind)


def _settle(store, runtime, session, metering, max_attempts, now, *, lifecycle, ids=None):
    has_real_ev = runtime.evidence is not None and callable(getattr(runtime.evidence, 'exists', None))
    result = runtime.read('result')
    usage, elapsed, unstarted = recovered_session_usage(result, lifecycle, session.record.role)
    with store.transaction() as transaction:
        current = transaction.load_session(session.record.session_id)
        if current.record.status != statuses.SESSION_RUNNING:
            return
        if has_real_ev:
            from plumb.kernel.session_input import reconcile_submitted_session_inputs

            reconcile_submitted_session_inputs(
                transaction, runtime, current.record.session_id,
                ids=ids, task_id=current.record.task_id, now=now,
            )
            current = transaction.load_session(session.record.session_id) or current
        settled = SessionResult(current.record.task_id, None, usage, stop_reason='interrupted')
        charged, _reason = settle_session_usage(
            transaction, current.record.session_id, current.record.task_id,
            settled, elapsed, metering=metering, unstarted=unstarted,
        )
        _release_interrupted(transaction, current, max_attempts)
        confirm_recovery_cleanup(transaction, current.record)
        from plumb.kernel.format_recovery import rearm_format_after_cleanup

        rearm_format_after_cleanup(transaction, current.record, cleanup_confirmed=True,
                                   evidence=runtime.evidence)
        transaction.append_decision(f'recovered-{current.record.session_id}', {
            'by': 'kernel', 'task_id': current.record.task_id, 'session_id': current.record.session_id,
            'disposition': 'interrupted', 'unobserved_wall_clock_s': None if result is None else 0,
            'reason': 'Cleanup confirmed; result was not accepted; prior charges are preserved.',
        })
    return {'new_charge': charged, 'unstarted': unstarted,
            'actual_elapsed_s': result['elapsed_s'] if result else (0.0 if unstarted else None),
            'wall_debit_s': elapsed,
            'policy': ('Unobserved runtime remains unknown; observed usage is preserved.'
                       if elapsed is None else
                       'Only confirmed elapsed execution is counted.')}


def _release_interrupted(store, session, max_attempts):
    from plumb.kernel.admission import clear_lead_demand

    record = session.record
    store.save_session(Stored(record.with_status(statuses.SESSION_BLOCKED).released(), session.revision))
    paused = store.load_task(record.task_id).record.status == statuses.PAUSING
    work = store.load_work_order(record.work_order_id)
    if work is not None:
        store.append_event(f'pause-{record.session_id}', {
            'task_id': record.task_id, 'kind': 'session_paused' if paused else 'session_interrupted',
            'session_id': record.session_id,
            'work_order_id': record.work_order_id, 'attempt': work.record.attempts,
        })
    if work is not None:
        state = statuses.PENDING if attempt_failures(store, work.record) < max_attempts else statuses.BLOCKED
        store.save_work_order(Stored(work.record.with_status(statuses.PAUSED if paused else state), work.revision))
    if record.role == 'lead':
        clear_lead_demand(store, record.task_id)
    finish_agent(store, record.session_id)


def _finish(store, evidence, ids, task_id, resume, receipts, cleanup, max_attempts, now, *,
            reconcile_callback=None, configured_provider_id=None,
            baseline_workspace_provider_id=_UNSET, baseline_env_provider_id=_UNSET):
    from plumb.kernel.attempt_execution import has_unreconciled_task_failure_cleanups

    recorded_at = SystemClock().now()
    pre_id = ids.mint('recovery')
    pre_receipts = list(receipts)
    pre_held = (
        any(s.record.task_id == task_id for s in store.list_inflight_sessions())
        or any(not r.get('cleanup_confirmed') for r in pre_receipts if isinstance(r, dict))
        or any(
            row.get('task_id') == task_id and row.get('cleanup_confirmed') is not True
            for _id, row, _rev in store._repo.list_collection('application_resources', task_id=task_id)
        )
        or any(
            row.get('task_id') == task_id and row.get('cleanup_confirmed') is not True
            for _id, row, _rev in store._repo.list_collection('lab_operations', task_id=task_id, cleanup_confirmed=False)
        )
        or has_unreconciled_task_failure_cleanups(store, task_id)
    )
    pre_confirmed = not pre_held and bool(cleanup.get('cleanup_confirmed', False))
    pre_state = _recovered_state(store, task_id, resume, pre_confirmed)
    pre_body = {
        'recovered': pre_confirmed,
        'resumed': pre_state == statuses.RUNNING,
        'status': pre_state,
        'cleanup_confirmed': pre_confirmed,
        'attempts': pre_receipts,
        'resources': cleanup,
        'task_id': task_id,
        'simulation': True,
        'evidence_id': pre_id,
        'recorded_at': recorded_at,
    }
    pre_bytes = json.dumps(pre_body, ensure_ascii=False).encode()
    evidence.put(task_id, pre_id, pre_bytes, kind='recovery')

    with store.transaction() as transaction:
        held = any(s.record.task_id == task_id for s in transaction.list_inflight_sessions())
        resources = transaction._repo.list_collection('application_resources', task_id=task_id)
        held = held or any(row.get('task_id') == task_id and row.get('cleanup_confirmed') is not True
                           for _id, row, _rev in resources)
        lab = transaction._repo.list_collection('lab_operations', task_id=task_id, cleanup_confirmed=False)
        held = held or any(row.get('task_id') == task_id and row.get('cleanup_confirmed') is not True
                           for _, row, _ in lab)
        unconfirmed_released = False
        if not held and cleanup.get('cleanup_confirmed', False):
            unconfirmed_released = _confirm_released_failure_cleanups(transaction, evidence, task_id, receipts)
        confirmed = (
            not held and not unconfirmed_released and cleanup.get('cleanup_confirmed') is True
            and all(row.get('cleanup_confirmed') is True for row in receipts)
            and not has_unreconciled_task_failure_cleanups(transaction, task_id)
        )
        task = transaction.load_task(task_id)
        state = _recovered_state(transaction, task_id, resume, confirmed)
        transaction.save_task(Stored(task.record.with_status(state), task.revision))
        if confirmed:
            _close_invocations(transaction, task_id, resume=bool(resume and state == statuses.RUNNING))
            from plumb.workflow.conductor.plan_correction import release_running_correction

            release_running_correction(transaction, task_id, only_dead_session=True)
        if state == statuses.RUNNING:
            if reconcile_callback is not None:
                reconcile_callback(transaction, task_id)
            _requeue_cancelled(transaction, task_id, max_attempts)
            recover_startup_failures(
                transaction, evidence, task_id, now, explicit_resume=bool(resume),
                ids=ids, configured_provider_id=configured_provider_id,
                baseline_workspace_provider_id=baseline_workspace_provider_id,
                baseline_env_provider_id=baseline_env_provider_id,
            )
            from plumb.workflow.conductor.planning_protocol import activate_protocol
            from plumb.workflow.conductor.planning_status import continue_planning

            activate_protocol(transaction, ids, task_id, now)
            continue_planning(transaction, ids, task_id, now)
            transaction.append_decision(ids.mint('op'), {
                'by': 'operator', 'task_id': task_id, 'disposition': 'approved',
                'reason': 'Explicit resume after confirmed cleanup; observed usage is preserved.',
            })
        if confirmed:
            from plumb.service.environment_hold_settlement import reconcile_holds

            reconcile_holds(transaction, ids, task_id)

        final_id = pre_id
        final_body = {
            'recovered': confirmed,
            'resumed': state == statuses.RUNNING,
            'status': state,
            'cleanup_confirmed': confirmed,
            'attempts': receipts,
            'resources': cleanup,
            'task_id': task_id,
            'simulation': True,
            'evidence_id': final_id,
            'recorded_at': recorded_at,
        }
        final_bytes = json.dumps(final_body, ensure_ascii=False).encode()
        if final_bytes != pre_bytes:
            final_id = ids.mint('recovery')
            final_body['evidence_id'] = final_id
            final_bytes = json.dumps(final_body, ensure_ascii=False).encode()
            evidence.put(task_id, final_id, final_bytes, kind='recovery')
        transaction.append_event(ids.mint('evt'), {'task_id': task_id, 'kind': 'recovery', **final_body})

    if confirmed:
        from plumb.persistence.agent_runtime_gc import prune_task_runtimes_on_settle

        prune_task_runtimes_on_settle(store, evidence, task_id)
    return final_body


def _requeue_cancelled(store, task_id, max_attempts):
    # A live worker can observe the takeover fence and settle before recovery gets its lock.
    # Its cancelled order still represents interrupted work; explicit stop was excluded above.
    from plumb.kernel.lab_admission import admission_blockers
    from plumb.kernel.runtime_recovery import DEDUP_AUTO_VERIFY_REASON

    has_lab_blockers = bool(admission_blockers(store, task_id))
    superseded = replacements(store, task_id)
    for work in store.list_work_orders(task_id):
        if work.record.status not in (statuses.CANCELLED, statuses.PAUSED):
            continue
        # A replacement or deduplication cancellation is a finished routing decision, not interrupted execution.
        if work.record.work_order_id in superseded or work.record.wait_reason == DEDUP_AUTO_VERIFY_REASON:
            continue
        rec = work.record
        if rec.waiting_for == 'lab_cleanup' and not has_lab_blockers:
            from dataclasses import replace
            rec = replace(rec, waiting_for='', wait_reason='')
        state = (statuses.PENDING if attempt_failures(store, rec) < max_attempts
                 else statuses.BLOCKED)
        if rec.waiting_for and rec.waiting_for not in PENDING_QUEUE_WAIT_KINDS:
            state = statuses.WAITING
        store.save_work_order(Stored(rec.with_status(state), work.revision))


def _recovered_state(store, task_id, resume, confirmed):
    current = store.load_task(task_id).record.status
    if current in (statuses.COMPLETED, statuses.BUDGET_EXHAUSTED):
        return current
    if current == statuses.CANCELLED and not _takeover_interrupted(store, task_id):
        return current
    if not confirmed:
        return statuses.PAUSING if current in (statuses.PAUSING, statuses.PAUSED) else statuses.CANCELLING
    if _operator_stopped(store, task_id):
        return statuses.CANCELLED
    if current in (statuses.PAUSING, statuses.PAUSED) and not resume:
        return statuses.PAUSED
    return statuses.RUNNING if resume else statuses.BLOCKED


def _takeover_interrupted(store, task_id):
    # A takeover fence can settle as cancelled before its next explicit cleanup/resume call.
    # A request made only after cancellation cannot itself grant permission to resume it.
    for decision in reversed(store.list_decisions(task_id)):
        if decision.get('by') != 'operator':
            continue
        action = decision.get('disposition')
        if action in ('approved', 'rejected', 'stopped'):
            return False
        if action != 'takeover_requested':
            continue
        prior = decision.get('status_before')
        if prior != statuses.CANCELLED:
            return prior in (statuses.RUNNING, statuses.CANCELLING)
    return False


def _confirm_released_failure_cleanups(store, evidence, task_id, receipts) -> bool:
    """Verify per-session cleanup for already-released sessions BEFORE confirming retry cleanup.

    Returns True when any released session still carries an unreconciled unconfirmed cleanup failure,
    blocking premature task-level recovery confirmation.
    """
    from plumb.kernel.attempt_execution import (
        session_cleanup_confirmed_with_store,
        session_unconfirmed_cleanup_sources,
    )
    from plumb.kernel.records import Session

    seen_sids = {
        str(r.get('session_id'))
        for r in (receipts or ())
        if isinstance(r, dict) and r.get('session_id')
    }
    has_real_evidence = evidence is not None and callable(getattr(evidence, 'exists', None))
    any_unconfirmed = False
    for _identifier, body, _revision in store._repo.list_collection('sessions', task_id=task_id):
        if body.get('status') != statuses.SESSION_BLOCKED:
            continue
        sid = body.get('session_id')
        if not sid:
            continue
        rt = SessionRuntime(evidence, task_id, sid) if has_real_evidence else None
        fail_unconfirmed, explicit_unconfirmed_receipt, fail_row = session_unconfirmed_cleanup_sources(
            store, rt, sid,
        )
        raw_receipt = rt.cleanup_receipt() if rt is not None else None
        if rt is not None:
            ng = rt.read('native-goal')
            if isinstance(ng, dict) and 'cleanup_confirmed' in ng and ng.get('cleanup_confirmed') is not True:
                any_unconfirmed = True
                continue

        if fail_unconfirmed or explicit_unconfirmed_receipt:
            if not has_real_evidence or not session_cleanup_confirmed_with_store(store, evidence, task_id, sid):
                any_unconfirmed = True
                continue
            confirm_recovery_cleanup(store, Session.from_dict(body))
            if sid not in seen_sids and (raw_receipt is None or raw_receipt.get('cleanup_confirmed') is not True):
                receipts.append({
                    'session_id': sid,
                    'cleanup_confirmed': True,
                    'basis': 'tracked_external_cleanup_reconciled',
                })
                seen_sids.add(sid)
        else:
            if not has_real_evidence or raw_receipt is None or raw_receipt.get('cleanup_confirmed') is True or fail_row is None:
                confirm_recovery_cleanup(store, Session.from_dict(body))
    return any_unconfirmed


def _unlink_pending_final_receipt(store, identifier: str) -> None:
    root = getattr(store, 'sessions_root', None)
    if not root:
        return

    def _do_unlink() -> None:
        try:
            (Path(root) / '.tasks' / f'{identifier}.pending_final.json').unlink(missing_ok=True)
        except OSError:
            pass

    repo = getattr(store, '_repo', None)
    tx_repo = None
    if repo is not None:
        if hasattr(repo, 'register_post_commit'):
            tx_repo = repo
        elif callable(getattr(repo, '_active_transaction', None)):
            active = repo._active_transaction()
            if active is not None and hasattr(active, 'register_post_commit'):
                tx_repo = active
    if tx_repo is not None:
        tx_repo.register_post_commit(('unlink_pending_final', identifier), _do_unlink)
    else:
        _do_unlink()


def supersede_dormant_invocations(store, task_id):
    for identifier, body, revision in store._repo.list_collection('dispatch_requests', task_id=task_id):
        if body.get('task_id') == task_id and body.get('status') in ('blocked', 'failed', 'paused'):
            store._repo.save('dispatch_requests', identifier, {**body, 'status': 'superseded'}, revision)
            _unlink_pending_final_receipt(store, identifier)


def _close_invocations(store, task_id, *, resume: bool = False):
    for identifier, body, revision in store._repo.list_collection('dispatch_requests', task_id=task_id):
        if body['task_id'] == task_id and body['status'] in ('queued', 'running', 'cancelling', 'pausing'):
            store._repo.save('dispatch_requests', identifier, {**body, 'status': 'interrupted'}, revision)
            _unlink_pending_final_receipt(store, identifier)
        elif resume and body.get('task_id') == task_id and body.get('status') in ('blocked', 'failed', 'paused'):
            store._repo.save('dispatch_requests', identifier, {**body, 'status': 'superseded'}, revision)
            _unlink_pending_final_receipt(store, identifier)


def _operator_stopped(store, task_id):
    return any(d.get('by') == 'operator' and d.get('disposition') == 'stopped'
               for d in store.list_decisions(task_id))


def _audit(store, evidence, ids, task_id, body):
    identifier = ids.mint('recovery')
    result = {**body, 'task_id': task_id, 'simulation': True, 'evidence_id': identifier,
              'recorded_at': SystemClock().now()}
    evidence.put(task_id, identifier, json.dumps(result, ensure_ascii=False).encode(), kind='recovery')
    store.append_event(ids.mint('evt'), {'task_id': task_id, 'kind': 'recovery', **result})
    return result

