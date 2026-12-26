"""Settle one claimed attempt without turning a recorded transport fault into task cancellation."""

import gzip
import re
import sqlite3
from threading import Lock
import traceback

from plumb.executor.base import ExecutorError
from plumb.kernel import gates, statuses
from plumb.kernel.cleanup_confirmation import (
    _collect_uncleaned_session_external_ids, _has_uncleaned_session_external_ops,
    session_cleanup_confirmed_with_store,
    # Existing callers also import these cleanup checks from the attempt module.
    _extract_receipt_group_snapshots as _extract_receipt_group_snapshots,
    has_unreconciled_task_failure_cleanups as has_unreconciled_task_failure_cleanups,
    session_unconfirmed_cleanup_sources as session_unconfirmed_cleanup_sources,
)
from plumb.kernel.format_recovery import archive_final
from plumb.persistence.session_runtime import RuntimeBusy, SessionRuntime
from plumb.persistence.write_gate import RepositoryBusy, run_settlement_write

INTERNAL_PRESTART_CIRCUIT_BREAKER_THRESHOLD = 3
SETTLEMENT_BUSY_DISPOSITION = 'settlement_busy'
_DYNAMIC_ID_TOKEN = re.compile(r'\b(?:sess|wo|agent|del|lab|evt|dec|task)-\d+\b')


class CoordinatorCircuitBreakerError(RuntimeError):
    """Raised when repeated identical internal pre-start errors trip the per-task circuit breaker."""

    def __init__(self, message, *, fingerprint, count, original_type):
        super().__init__(message)
        self.fingerprint = fingerprint
        self.count = count
        self.original_type = original_type


def _is_storage_or_shared_state_error(error: BaseException) -> bool:
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (sqlite3.Error, RepositoryBusy, RuntimeBusy, MemoryError, OSError)):
            return True
        current = current.__cause__ or current.__context__
    return False


def _has_uncleaned_session_lab_ops(store, task_id: str, session_id: str) -> bool:
    repo = getattr(store, '_repo', None)
    if repo is None:
        return False
    try:
        return _has_uncleaned_session_external_ops(store, task_id, session_id)
    except Exception:
        return True


def persist_traceback_blob(evidence, task_id: str, session_id: str, error: BaseException) -> str | None:
    if evidence is None or not task_id or not session_id:
        return None
    try:
        rendered = ''.join(traceback.format_exception(type(error), error, error.__traceback__))
        ref = f'{session_id}-traceback'
        if not evidence.exists(task_id, ref):
            evidence.put(task_id, ref, rendered.encode('utf-8', errors='replace'),
                         kind='session_traceback')
        return ref
    except Exception:
        return None


def _error_fingerprint(phase: str, error: BaseException) -> tuple[str, str, str]:
    normalized = _DYNAMIC_ID_TOKEN.sub('<id>', str(error or '').strip())[:160]
    return (phase, type(error).__name__, normalized)


def _record_prestart_streak(kernel, task_id: str, fingerprint: tuple[str, str, str]) -> int:
    lock = getattr(kernel, '_internal_error_lock', None)
    if lock is None:
        lock = kernel._internal_error_lock = Lock()
        kernel._internal_error_streaks = {}
    with lock:
        prev = kernel._internal_error_streaks.get(task_id)
        if prev is not None and prev[0] == fingerprint:
            count = prev[1] + 1
        else:
            count = 1
        kernel._internal_error_streaks[task_id] = (fingerprint, count)
        return count


def _reset_prestart_streak(kernel, task_id: str) -> None:
    lock = getattr(kernel, '_internal_error_lock', None)
    streaks = getattr(kernel, '_internal_error_streaks', None)
    if lock is not None and streaks is not None:
        with lock:
            streaks.pop(task_id, None)


class CompletedSessionWriteBusy(RepositoryBusy):
    """Carry completed observations across a failed post-execution write admission."""

    def __init__(self, error, result, elapsed, *, phase: str = 'settlement', initial_ids=()):
        diag = dict(getattr(error, 'diagnostics', None) or {})
        super().__init__(str(error), diagnostics=diag)
        self.result = result
        self.elapsed = elapsed
        self.phase = phase
        self.initial_ids = tuple(initial_ids or ())


class FailedSessionWriteBusy(RepositoryBusy):
    """Carry an original ExecutorError, partial usage, and elapsed across write contention."""

    def __init__(self, busy_error, original_error: ExecutorError, elapsed, *,
                 unstarted: bool = False, completed_result=None, initial_ids=()):
        diag = dict(getattr(busy_error, 'diagnostics', None) or {})
        super().__init__(str(busy_error), diagnostics=diag)
        self.original_error = original_error
        self.elapsed = elapsed
        self.unstarted = bool(unstarted)
        self.completed_result = completed_result
        self.prior_cleanup_confirmed = original_error.cleanup_confirmed
        self.prior_diagnostics = dict(original_error.diagnostics or {})
        self.initial_ids = tuple(initial_ids or ())


def archive_result(kernel, request, session_id, result, elapsed, *, raw_stdout=None,
                   diagnostics=None, cleanup_confirmed=True):
    archive_final(kernel._evidence, kernel._store.load_session(session_id).record, result)
    archive_id = f'{session_id}-events'
    raw = '\n'.join(result.raw_events) if raw_stdout is None else raw_stdout
    kernel._evidence.put(request.task_id, archive_id, gzip.compress(raw.encode('utf-8'), mtime=0),
                         kind='session_events_gzip')
    if request.publish_runtime is not None:
        extra_snap = {}
        if cleanup_confirmed is not True:
            snap_ids = _collect_uncleaned_session_external_ids(kernel._store, request.task_id, session_id)
            if snap_ids is not None:
                extra_snap['unconfirmed_external_ops_at_receipt'] = snap_ids
                if not snap_ids:
                    extra_snap['untracked_cleanup_fault'] = True
        request.publish_runtime({
            'phase': 'result', 'usage': result.usage.as_dict(), 'elapsed_s': elapsed,
            'stop_reason': result.stop_reason, 'output_error': result.output_error,
            'event_archive': archive_id, 'cleanup_confirmed': cleanup_confirmed,
            **({'thread_id': result.thread_id} if result.thread_id else {}),
            **({'turn_id': result.turn_id} if result.turn_id else {}),
            **extra_snap,
            **({'finalization_diagnostics': result.finalization_diagnostics}
               if result.finalization_diagnostics is not None else {}),
            **({'usage_diagnostics': result.usage_diagnostics}
               if result.usage_diagnostics is not None else {}),
            **({'execution_error': diagnostics} if diagnostics else {})})


def archive_completed_session(kernel, request, session_id, result, elapsed):
    from plumb.kernel.author_patch import compose_author_patch
    from plumb.kernel.session_input import reconcile_submitted_session_inputs

    pub_owner = getattr(getattr(request, 'publish_runtime', None), '__self__', None)
    pending_ids = tuple(getattr(pub_owner, 'initial_ids', ()) or ())
    try:
        # Preserve the successful protocol result on disk before any DB metadata write can contend.
        kernel._archive_result(request, session_id, result, elapsed)
        runtime = (
            SessionRuntime(kernel._evidence, request.task_id, session_id)
            if getattr(kernel, '_evidence', None) is not None
            else None
        )
        now_val = kernel._clock.now() if getattr(kernel, '_clock', None) is not None else 0.0

        def _sync_session_metadata():
            reconcile_submitted_session_inputs(
                kernel._store,
                runtime,
                session_id,
                fallback_initial_ids=pending_ids,
                ids=getattr(kernel, '_ids', None),
                task_id=request.task_id,
                now=now_val,
                force_deliver_fallback=(result.stop_reason is None),
                result=result,
            )

        run_settlement_write(_sync_session_metadata)
        return compose_author_patch(kernel._store, kernel._evidence,
                                    kernel._store.load_session(session_id).record, result)
    except RepositoryBusy as error:
        raise CompletedSessionWriteBusy(
            error, result, elapsed, phase='settlement', initial_ids=pending_ids,
        ) from error


def commit_completed_session(kernel, work_order, session, result, elapsed, *, request=None):
    pub_owner = getattr(getattr(request, 'publish_runtime', None), '__self__', None)
    pending_ids = tuple(getattr(pub_owner, 'initial_ids', ()) or ())
    try:
        return kernel._commit_delivery(work_order, session, result, elapsed).disposition
    except RepositoryBusy as error:
        raise CompletedSessionWriteBusy(
            error, result, elapsed, phase='settlement', initial_ids=pending_ids,
        ) from error


def _record_busy(kernel, task_id, session_id, error):
    loaded = kernel._store.load_session(session_id)
    if loaded is None or loaded.record.status != statuses.SESSION_RUNNING:
        return
    runtime = SessionRuntime(kernel._evidence, task_id, session_id)
    fallback_initial_ids = tuple(getattr(error, 'initial_ids', ()) or ())
    has_started_evidence = bool(
        isinstance(runtime, SessionRuntime)
        and getattr(kernel, '_evidence', None) is not None
        and (runtime.read('spawned') is not None or bool(runtime._process_groups()))
    ) or _has_uncleaned_session_external_ops(kernel._store, task_id, session_id)
    if isinstance(error, FailedSessionWriteBusy):
        orig = error.original_error
        completed = error.completed_result is not None
        orig_diag = dict(orig.diagnostics or {})
        busy_diag = {
            k: v for k, v in (getattr(error, 'diagnostics', None) or {}).items()
            if v is not None
        }
        diag = {
            **orig_diag,
            'error_kind': orig_diag.get('error_kind', 'executor_error'),
            'settlement_write_busy': True,
            **({'settlement_busy_diagnostics': busy_diag} if busy_diag else {}),
        }
        zero_partial = (
            orig.partial_result is None
            or (
                (orig.partial_result.usage.input_tokens or 0) == 0
                and (orig.partial_result.usage.output_tokens or 0) == 0
            )
        )
        unstarted = bool(
            not completed
            and not has_started_evidence
            and diag.get('process_started') is not True
            and (
                error.unstarted
                or diag.get('process_started') is False
                or (diag.get('turn_start_attempted') is False and zero_partial)
            )
        )
        if orig.cleanup_confirmed is not True:
            clean_ok = orig.cleanup_confirmed
        else:
            clean_ok = not _has_uncleaned_session_external_ops(kernel._store, task_id, session_id)
        failure = ExecutorError(
            str(orig),
            cleanup_confirmed=clean_ok,
            partial_result=orig.partial_result,
            raw_stdout=orig.raw_stdout,
            diagnostics=diag,
        )
        elapsed_val = error.elapsed
        comp_res = error.completed_result
    else:
        from plumb.kernel.execution import is_zero_unstarted_result_receipt

        completed = isinstance(error, CompletedSessionWriteBusy)
        comp_res = error.result if completed else None
        comp_stop_reason = getattr(comp_res, 'stop_reason', None) if completed else None
        unstopped_completed = bool(completed and comp_stop_reason is None)
        prior_diag = getattr(error, 'prior_diagnostics', None) or {}
        extra_diag = {
            k: v for k, v in (getattr(error, 'diagnostics', None) or {}).items()
            if v is not None
        }
        diag = {'error_kind': 'repository_busy', 'source': 'session_completion', **extra_diag, **prior_diag}
        if unstopped_completed:
            diag['phase'] = getattr(error, 'phase', None) or 'settlement'
            diag['model_turn_completed'] = True
        explicit_unstarted = bool(not unstopped_completed and diag.get('process_started') is False)
        res_blob = (
            runtime.read('result')
            if isinstance(runtime, SessionRuntime) and getattr(kernel, '_evidence', None) is not None
            else None
        )
        zero_comp_usage = (
            comp_res is None
            or (
                (comp_res.usage.input_tokens or 0) == 0
                and (comp_res.usage.output_tokens or 0) == 0
                and (comp_res.usage.cached_input_tokens or 0) == 0
            )
        )
        inferred_unstarted = bool(
            not unstopped_completed
            and not explicit_unstarted
            and not hasattr(error, 'prior_cleanup_confirmed')
            and zero_comp_usage
            and isinstance(runtime, SessionRuntime)
            and getattr(kernel, '_evidence', None) is not None
            and not _has_uncleaned_session_external_ops(kernel._store, task_id, session_id)
            and runtime.read('spawned') is None
            and not runtime._process_groups()
            and runtime.read('finished') is None
            and (res_blob is None or is_zero_unstarted_result_receipt(res_blob))
        )
        unstarted = explicit_unstarted or inferred_unstarted
        if unstarted:
            diag.setdefault('phase', 'preparation')
            diag['process_started'] = False
            diag['source'] = 'session_preparation'
            if isinstance(runtime, SessionRuntime) and getattr(kernel, '_evidence', None) is not None:
                try:
                    runtime.record_not_started(
                        phase=diag.get('phase') or 'preparation',
                        reason=str(error),
                        error_kind=diag.get('error_kind') or 'repository_busy',
                        exception_type=type(error).__name__,
                    )
                except Exception:
                    pass
        if hasattr(error, 'prior_cleanup_confirmed') and error.prior_cleanup_confirmed is not True:
            clean_ok = error.prior_cleanup_confirmed
        else:
            clean_ok = (
                bool(runtime.cleanup_receipt()['cleanup_confirmed'])
                and not _has_uncleaned_session_external_ops(kernel._store, task_id, session_id)
            )
        failure = ExecutorError(str(error), cleanup_confirmed=clean_ok, diagnostics=diag)
        elapsed_val = (0.0 if unstarted else error.elapsed) if completed else (0.0 if unstarted else None)
    if clean_ok is not True and 'unconfirmed_external_ops_at_receipt' not in diag:
        snap_ids = _collect_uncleaned_session_external_ids(kernel._store, task_id, session_id)
        if snap_ids is not None:
            diag['unconfirmed_external_ops_at_receipt'] = snap_ids
            if not snap_ids:
                diag['untracked_cleanup_fault'] = True
            failure = ExecutorError(
                str(failure),
                cleanup_confirmed=clean_ok,
                partial_result=failure.partial_result,
                raw_stdout=failure.raw_stdout,
                diagnostics=diag,
            )
    try:
        run_settlement_write(
            lambda: kernel._record_executor_error(
                task_id, session_id, failure, elapsed_val,
                unstarted=unstarted,
                completed_result=comp_res,
                initial_ids=fallback_initial_ids,
            )
        )
    except RepositoryBusy:
        writer = getattr(runtime, 'append', None) or getattr(runtime, 'publish', None)
        if callable(writer):
            clock = getattr(kernel, '_clock', None)
            occurred_at = clock.now() if clock is not None else None
            busy_payload = {
                'phase': 'settlement_busy',
                'error_kind': diag.get('error_kind') or 'repository_busy',
                'reason': str(failure),
                'cleanup_confirmed': clean_ok,
                'unstarted': bool(unstarted),
                'completed': bool(completed),
                'elapsed_s': elapsed_val,
                'occurred_at': occurred_at,
                'diagnostics': diag,
            }
            if comp_res is not None:
                busy_payload['stop_reason'] = comp_res.stop_reason
            res_for_ids = comp_res or getattr(failure, 'partial_result', None)
            if res_for_ids is not None:
                if getattr(res_for_ids, 'thread_id', None):
                    busy_payload['thread_id'] = res_for_ids.thread_id
                if getattr(res_for_ids, 'turn_id', None):
                    busy_payload['turn_id'] = res_for_ids.turn_id
            if fallback_initial_ids:
                busy_payload['initial_ids'] = list(fallback_initial_ids)
            if 'unconfirmed_external_ops_at_receipt' in diag:
                busy_payload['unconfirmed_external_ops_at_receipt'] = diag['unconfirmed_external_ops_at_receipt']
            if diag.get('untracked_cleanup_fault') is True:
                busy_payload['untracked_cleanup_fault'] = True
            try:
                writer(busy_payload)
            except Exception:
                pass
        raise


def settle_deferred_busy_session(
    store,
    evidence,
    *,
    session_id: str,
    runtime: SessionRuntime,
    busy_receipt: dict,
    now: float,
    ids=None,
    metering: bool = True,
    cleanup_confirmed_override: bool | None = None,
    effective_task_status: str | None = None,
    confirm_recovery: bool = False,
) -> dict | None:
    """Unified pure-kernel deferred fault accounting across reconcile, LeaseManager.reap, and takeover."""
    from plumb.contracts.executor import SessionResult, UsageRecord
    from plumb.kernel.admission import clear_lead_demand
    from plumb.kernel.execution import recovered_session_usage, settle_session_usage
    from plumb.kernel.format_recovery import rearm_format_after_cleanup
    from plumb.kernel.runtime_failures import (
        confirm_recovery_cleanup,
        record_failure,
        settle_failed_session,
    )

    result_receipt = runtime.read('result')
    lifecycle = runtime.lifecycle_receipt()

    with store.transaction(label='kernel.settle_deferred_busy') as tx:
        fresh = tx.load_session(session_id)
        if fresh is None or fresh.record.status != statuses.SESSION_RUNNING:
            return None
        task_id = fresh.record.task_id
        if tx.load_task(task_id) is None:
            return None
        if (
            tx._repo.load('runtime_failures', session_id) is not None
            and tx._repo.load('session_accounting', session_id) is not None
        ):
            return None

        # Replay runtime thread/turn binding and durable input_submitted / input_steer acknowledgements.
        from plumb.kernel.session_input import reconcile_submitted_session_inputs

        if 'stop_reason' in busy_receipt:
            eff_stop_reason = busy_receipt.get('stop_reason')
        elif isinstance(result_receipt, dict):
            eff_stop_reason = result_receipt.get('stop_reason')
        else:
            eff_stop_reason = 'executor_error'
        reconcile_submitted_session_inputs(
            tx,
            runtime,
            session_id,
            fallback_initial_ids=tuple(busy_receipt.get('initial_ids') or ()),
            ids=ids,
            task_id=task_id,
            now=now,
            force_deliver_fallback=bool(busy_receipt.get('completed') and eff_stop_reason is None),
        )
        fresh = tx.load_session(session_id) or fresh

        if _has_uncleaned_session_external_ops(tx, task_id, session_id):
            clean_ok = False
        elif cleanup_confirmed_override is True:
            clean_ok = True
        elif 'cleanup_confirmed' in busy_receipt and busy_receipt.get('cleanup_confirmed') is not True:
            if session_cleanup_confirmed_with_store(tx, evidence, task_id, session_id):
                clean_ok = True
            else:
                clean_ok = busy_receipt.get('cleanup_confirmed')
        elif (
            isinstance(result_receipt, dict)
            and 'cleanup_confirmed' in result_receipt
            and result_receipt.get('cleanup_confirmed') is not True
        ):
            if session_cleanup_confirmed_with_store(tx, evidence, task_id, session_id):
                clean_ok = True
            else:
                clean_ok = result_receipt.get('cleanup_confirmed')
        else:
            clean_ok = (
                bool(lifecycle.get('cleanup_confirmed'))
                and not _has_uncleaned_session_external_ops(tx, task_id, session_id)
            )

        completed = bool(busy_receipt.get('completed'))
        unstopped_completed = bool(completed and eff_stop_reason is None)
        if isinstance(result_receipt, dict):
            usage, rec_elapsed, rec_unstarted = recovered_session_usage(
                result_receipt, lifecycle, fresh.record.role,
            )
            unstarted = bool(busy_receipt.get('unstarted', rec_unstarted)) and not unstopped_completed
            elapsed_val = (
                0.0
                if unstarted
                else (
                    busy_receipt.get('elapsed_s')
                    if busy_receipt.get('elapsed_s') is not None
                    else rec_elapsed
                )
            )
            if unstarted:
                usage = UsageRecord(
                    input_tokens=0, cached_input_tokens=0, output_tokens=0, cost_usd=0.0, complete=True,
                )
            recovered_res = SessionResult(
                task_id,
                None,
                usage,
                stop_reason=(
                    result_receipt.get('stop_reason')
                    if completed
                    else (result_receipt.get('stop_reason') or 'executor_error')
                ),
                output_error=result_receipt.get('output_error'),
                finalization_diagnostics=result_receipt.get('finalization_diagnostics'),
                usage_diagnostics=result_receipt.get('usage_diagnostics'),
            )
        else:
            unstarted = bool(busy_receipt.get('unstarted', False)) and not unstopped_completed
            elapsed_val = (
                0.0
                if unstarted
                else busy_receipt.get('elapsed_s')
            )
            usage = (
                UsageRecord(input_tokens=0, cached_input_tokens=0, output_tokens=0, cost_usd=0.0, complete=True)
                if (unstarted or fresh.record.role in ('analysis', 'deployment'))
                else UsageRecord()
            )
            recovered_res = None

        diag = dict(busy_receipt.get('diagnostics') or {})
        if busy_receipt.get('error_kind') and 'error_kind' not in diag:
            diag['error_kind'] = busy_receipt['error_kind']
        if clean_ok is not True and lifecycle.get('local_process_cleanup_confirmed') is True:
            diag.setdefault('local_process_cleanup_confirmed', True)
        reason = str(busy_receipt.get('reason') or 'Repository write lock remained busy.')
        if unstarted and evidence is not None:
            try:
                runtime.record_not_started(
                    phase=diag.get('phase') or 'preparation',
                    reason=reason,
                    error_kind=diag.get('error_kind'),
                    exception_type=diag.get('exception_type'),
                    traceback_ref=diag.get('traceback_ref'),
                )
            except Exception:
                pass

        settled_res = (
            recovered_res
            if recovered_res is not None
            else SessionResult(task_id, None, usage, stop_reason='executor_error')
        )
        charged, _ = settle_session_usage(
            tx, session_id, task_id, settled_res, elapsed_val,
            metering=metering, unstarted=unstarted,
        )
        failure_err = ExecutorError(
            reason,
            cleanup_confirmed=clean_ok,
            partial_result=(recovered_res if not unstopped_completed else None),
            diagnostics=diag,
        )
        occ = busy_receipt.get('occurred_at')
        recorded_at = min(now, float(occ)) if isinstance(occ, (int, float)) else now
        fresh = tx.load_session(session_id) or fresh
        failure = record_failure(tx, fresh.record, failure_err, recorded_at)
        settle_failed_session(
            tx, fresh, failure_err, failure,
            ids=ids, now=now, effective_task_status=effective_task_status,
        )
        if confirm_recovery and clean_ok is True:
            confirm_recovery_cleanup(tx, fresh.record)
        after_sess = tx.load_session(session_id)
        released_now = after_sess is not None and after_sess.record.status != statuses.SESSION_RUNNING
        if fresh.record.role == 'lead' and released_now:
            clear_lead_demand(tx, task_id)
        if fresh.record.work_order_id:
            settled_wo = tx.load_work_order(fresh.record.work_order_id)
            if settled_wo is not None:
                from plumb.kernel.material_input_state import reconcile_on_static_producer_exit

                reconcile_on_static_producer_exit(
                    tx, evidence, ids, settled_wo.record,
                    reason=(
                        f'Static producer {settled_wo.record.work_order_id} exited on session failure '
                        f'({settled_wo.record.status}).'
                    ),
                )
        rearm_format_after_cleanup(
            tx, fresh.record, cleanup_confirmed=clean_ok,
            diagnostics=diag, evidence=evidence,
        )
        dec_id = (
            ids.mint('dec')
            if ids is not None
            else f'dec-busy-settled-{session_id}'
        )
        if tx._repo.load('decisions', dec_id) is None:
            tx.append_decision(dec_id, {
                'by': 'kernel',
                'task_id': task_id,
                'session_id': session_id,
                'work_order_id': failure['work_order_id'],
                'failure_id': session_id,
                'disposition': 'blocked',
                'reason': str(failure_err),
            })
        transient_kinds = ('provider_rate_limit', 'provider_quota_exhausted', 'repository_busy')
        if (
            failure.get('work_order_id')
            and diag.get('error_kind') not in transient_kinds
            and failure.get('error_kind') not in transient_kinds
        ):
            failed_wo = tx.load_work_order(failure['work_order_id'])
            if failed_wo is not None and getattr(failed_wo.record, 'expert_id', '') == 'dynamic_prober':
                from plumb.kernel.vuln_ledger import VulnLedgerReducer

                VulnLedgerReducer.rollback_verifying(
                    tx, task_id, failed_wo.record.work_order_id, reason=f'executor_error: {failure_err}',
                )
        return {
            'session_id': session_id,
            'cleanup_confirmed': clean_ok,
            'released': released_now,
            'failure': failure,
            'accounting': {
                'new_charge': charged,
                'unstarted': unstarted,
                'actual_elapsed_s': elapsed_val,
                'wall_debit_s': elapsed_val,
                'policy': (
                    'Unobserved runtime remains unknown; observed usage is preserved.'
                    if elapsed_val is None
                    else 'Only confirmed elapsed execution is counted.'
                ),
            },
        }


def reconcile_settlement_busy_sessions(kernel, task_id: str | None = None) -> list[str]:
    """Replay deferred failure accounting for orphaned sessions holding a ``settlement_busy`` receipt."""
    evidence = getattr(kernel, '_evidence', None)
    if evidence is None:
        return []
    reconciled: list[str] = []
    for stored in kernel._store.list_inflight_sessions():
        sess = stored.record
        if task_id is not None and sess.task_id != task_id:
            continue
        if sess.status != statuses.SESSION_RUNNING:
            continue
        repo = getattr(kernel._store, '_repo', None)
        load_fn = getattr(repo, 'load', None)
        if (
            callable(load_fn)
            and load_fn('runtime_failures', sess.session_id) is not None
            and load_fn('session_accounting', sess.session_id) is not None
        ):
            continue
        runtime = SessionRuntime(evidence, sess.task_id, sess.session_id)
        if not isinstance(runtime.read('settlement_busy'), dict):
            continue
        try:
            with runtime.lock():
                fresh = kernel._store.load_session(sess.session_id)
                if fresh is None or fresh.record.status != statuses.SESSION_RUNNING:
                    continue
                busy_receipt = runtime.read('settlement_busy')
                if not isinstance(busy_receipt, dict):
                    continue
                outcome = run_settlement_write(
                    lambda s=sess, rt=runtime, br=busy_receipt: settle_deferred_busy_session(
                        kernel._store,
                        evidence,
                        session_id=s.session_id,
                        runtime=rt,
                        busy_receipt=br,
                        now=kernel._clock.now(),
                        ids=kernel._ids,
                        metering=kernel._metering is not None,
                    )
                )
                if outcome is not None:
                    reconciled.append(sess.session_id)
        except RuntimeBusy:
            continue
    return reconciled


def execute_claimed(kernel, work_order, report, task_id, session, policy):
    session_id = session.record.session_id
    try:
        disposition = kernel._execute_locked(work_order, report, task_id, session, policy)
        _reset_prestart_streak(kernel, task_id)
        return disposition
    except FailedSessionWriteBusy as error:
        if kernel._store._repo.load('session_accounting', session_id) is None:
            try:
                _record_busy(kernel, task_id, session_id, error)
            except RepositoryBusy:
                return SETTLEMENT_BUSY_DISPOSITION
        return gates.BLOCKED
    except ExecutorError as error:
        if kernel._store._repo.load('session_accounting', session_id) is None:
            try:
                run_settlement_write(lambda: kernel._record_executor_error(task_id, session_id, error, None))
            except RepositoryBusy as busy_err:
                wrapped = FailedSessionWriteBusy(busy_err, error, None)
                try:
                    _record_busy(kernel, task_id, session_id, wrapped)
                except RepositoryBusy:
                    return SETTLEMENT_BUSY_DISPOSITION
                return gates.BLOCKED
        # Transport faults are already durable work outcomes. Raising here would turn
        # one isolated failure into the coordinator's cancellation of every sibling.
        return gates.BLOCKED
    except RepositoryBusy as error:
        try:
            _record_busy(kernel, task_id, session_id, error)
        except RepositoryBusy:
            return SETTLEMENT_BUSY_DISPOSITION
        return gates.BLOCKED
    except RuntimeBusy:
        # Another active owner holds this session's execution lock; NEVER write not_started
        # or mutate its session status.
        raise
    except Exception as error:
        runtime = SessionRuntime(kernel._evidence, task_id, session_id)
        try:
            uncleaned_lab = _has_uncleaned_session_lab_ops(kernel._store, task_id, session_id)
            process_started = bool(uncleaned_lab or runtime.read('spawned') or runtime._process_groups())
            registered = runtime.read('registered') is not None
        except Exception:
            uncleaned_lab = True
            process_started = True
            registered = True
        phase = ('execution' if process_started
                 else 'pre_start' if registered
                 else 'preparation')
        tb_ref = persist_traceback_blob(kernel._evidence, task_id, session_id, error)
        cleanup_confirmed = False
        recorded_ok = False
        try:
            if not process_started:
                runtime.record_not_started(
                    phase=phase,
                    reason=str(error),
                    error_kind='internal_prestart_error',
                    exception_type=type(error).__name__,
                    traceback_ref=tb_ref,
                )
            receipt = runtime.cleanup_receipt()
            cleanup_confirmed = bool(receipt.get('cleanup_confirmed')) and not uncleaned_lab
            current = kernel._store.load_session(session_id).record
            if current.status == statuses.SESSION_RUNNING:
                diagnostics = {
                    'error_kind': 'internal_prestart_error' if not process_started else 'internal_execution_error',
                    'phase': phase,
                    'process_started': process_started,
                    'turn_start_attempted': False if not process_started else None,
                    'exception_type': type(error).__name__,
                    **({'traceback_ref': tb_ref} if tb_ref else {}),
                }
                failure = ExecutorError(
                    str(error),
                    cleanup_confirmed=cleanup_confirmed,
                    diagnostics=diagnostics,
                )
                run_settlement_write(
                    lambda: kernel._record_executor_error(
                        task_id,
                        session_id,
                        failure,
                        0.0 if not process_started else None,
                        unstarted=not process_started,
                    )
                )
            recorded_ok = True
        except Exception:
            # Never mask the root exception with a secondary persistence or evidence error;
            # because recording failed, this error cannot be isolated and must escalate.
            recorded_ok = False

        if (recorded_ok
                and not process_started
                and cleanup_confirmed
                and not _is_storage_or_shared_state_error(error)):
            fingerprint = _error_fingerprint(phase, error)
            streak = _record_prestart_streak(kernel, task_id, fingerprint)
            if streak < INTERNAL_PRESTART_CIRCUIT_BREAKER_THRESHOLD:
                return gates.BLOCKED
            _reset_prestart_streak(kernel, task_id)
            raise CoordinatorCircuitBreakerError(
                f'Isolated internal pre-start error repeated {streak} consecutive times '
                f'({type(error).__name__} in {phase}): {error}',
                fingerprint=fingerprint,
                count=streak,
                original_type=type(error).__name__,
            ) from error
        raise
