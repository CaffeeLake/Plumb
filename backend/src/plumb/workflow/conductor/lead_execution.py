"""One coordinator owns Lead preparation and settlement while the model runs asynchronously."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

from plumb.executor.base import ExecutorError
from plumb.kernel import statuses
from plumb.kernel.attempt_execution import (
    CompletedSessionWriteBusy, FailedSessionWriteBusy, _has_uncleaned_session_external_ops,
    archive_completed_session,
)
from plumb.kernel.execution import execution_block_reason, finish_stopped_task, settle_session_usage, spend_round
from plumb.kernel.runtime_failures import execution_succeeded
from plumb.kernel.research_contract import enabled
from plumb.workflow.conductor.impact import dispatch_guard
from plumb.workflow.conductor.lead_preparation import prepare_lead
from plumb.workflow.conductor.lead_format import latest_lead_format, blocked_input_review
from plumb.workflow.conductor.plan_results import remember_results
from plumb.workflow.conductor.supervision import remember_observation
from plumb.persistence.session_runtime import RuntimeBusy, SessionRuntime
from plumb.persistence.write_gate import RepositoryBusy, run_settlement_write


def complete_lead(conductor, report, task_id, session_id, descriptor, research_inputs,
                  research_stage, feedback, final_attempt, review_only):
    kernel, store = conductor._kernel, conductor._store
    done, wake = Event(), Event()
    conductor._lead_runs[task_id] = done
    kernel._lead_wakes[task_id] = wake
    try:
        request, context = prepare_lead(conductor, report, task_id, session_id, descriptor,
                                    research_inputs, feedback, review_only)
        result, elapsed, interruption = _execute(conductor, request, session_id, wake)
        outcome = _settle(conductor, report, request, result, elapsed, context,
                          research_inputs, research_stage, allow_block=final_attempt)
        if interruption is not None:
            raise interruption
        return outcome
    except ExecutorError as error:
        return conductor._planning_fault(task_id, session_id, str(error), allow_block=final_attempt)
    except RepositoryBusy as error:
        from plumb.kernel.attempt_execution import _record_busy
        from plumb.workflow.conductor.loop import PlanRoundResult

        try:
            _record_busy(kernel, task_id, session_id, error)
            fault_reason = str(error.original_error) if isinstance(error, FailedSessionWriteBusy) else str(error)
            return conductor._planning_fault(task_id, session_id, fault_reason, allow_block=final_attempt)
        except RepositoryBusy as secondary:
            interrupted = bool(execution_block_reason(store, task_id))
            return PlanRoundResult(
                session_id,
                reason=str(secondary),
                waiting=not interrupted,
                plan_rejected=interrupted,
                interrupted=interrupted,
                execution_failed=True,
            )
    except BaseException as error:
        from plumb.kernel.attempt_execution import persist_traceback_blob

        try:
            runtime = SessionRuntime(kernel._evidence, task_id, session_id)
            uncleaned_ext = _has_uncleaned_session_external_ops(store, task_id, session_id)
            process_started = bool(uncleaned_ext or runtime.read('spawned') or runtime._process_groups())
            registered = runtime.read('registered') is not None
            phase = ('execution' if process_started
                     else 'pre_start' if registered
                     else 'preparation')
            tb_ref = persist_traceback_blob(kernel._evidence, task_id, session_id, error)
            is_interrupt = not isinstance(error, Exception)
            error_kind = ('operator_interrupted' if is_interrupt
                          else 'internal_prestart_error' if not process_started
                          else 'internal_execution_error')
            if not process_started:
                runtime.record_not_started(
                    phase=phase,
                    reason=str(error),
                    error_kind=error_kind,
                    exception_type=type(error).__name__,
                    traceback_ref=tb_ref,
                )
            if store.load_session(session_id).record.status == statuses.SESSION_RUNNING:
                receipt = runtime.cleanup_receipt()
                clean_ok = bool(receipt.get('cleanup_confirmed')) and not uncleaned_ext
                diagnostics = {
                    'error_kind': error_kind,
                    'phase': phase,
                    'process_started': process_started,
                    'turn_start_attempted': False if not process_started else None,
                    'exception_type': type(error).__name__,
                    **({'traceback_ref': tb_ref} if tb_ref else {}),
                }
                run_settlement_write(
                    lambda: kernel._record_executor_error(
                        task_id,
                        session_id,
                        ExecutorError(str(error), cleanup_confirmed=clean_ok,
                                      diagnostics=diagnostics),
                        0.0 if not process_started else None,
                        unstarted=not process_started,
                    )
                )
            from plumb.workflow.conductor.plan_correction import release_running_correction

            def _release_corr():
                with store.transaction() as tx:
                    release_running_correction(tx, task_id, session_id)

            run_settlement_write(_release_corr)
        except Exception:
            pass
        raise
    finally:
        wake.set()
        done.set()
        conductor._lead_runs.pop(task_id, None)
        kernel._lead_wakes.pop(task_id, None)



def _execute(conductor, request, session_id, wake):
    kernel = conductor._kernel
    if not enabled(conductor._store, request.task_id):
        result, elapsed = kernel.execute_session(request, session_id, executor=conductor._executor)
        return result, elapsed, None
    interruption = None
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='plumb-lead') as pool:
        future = pool.submit(_model_result, conductor, request)
        future.add_done_callback(lambda _future: wake.set())
        try:
            _coordinate(conductor, request.task_id, future, wake)
        except BaseException as error:
            interruption = error
            source = ('keyboard_interrupt' if isinstance(error, KeyboardInterrupt)
                      else 'coordinator_interrupted' if not isinstance(error, Exception)
                      else 'lead_error')
            kernel.interrupt_task(
                request.task_id,
                source=source,
                error_type=type(error).__name__,
                reason=str(error),
                session_id=session_id,
                failure_id=session_id,
            )
        result, error, elapsed = future.result()
    # Only the Task owner archives/finalizes. A worker never charges a second result.
    if error is not None:
        pub_owner = getattr(getattr(request, 'publish_runtime', None), '__self__', None)
        pending_ids = tuple(getattr(pub_owner, 'initial_ids', ()) or ())
        try:
            run_settlement_write(
                lambda: kernel._record_executor_error(
                    request.task_id, session_id, error, elapsed,
                    request=request, initial_ids=pending_ids,
                )
            )
        except RepositoryBusy as busy_err:
            raise FailedSessionWriteBusy(
                busy_err, error, elapsed, initial_ids=pending_ids,
            ) from busy_err
        raise error
    result = archive_completed_session(kernel, request, session_id, result, elapsed)
    return result, elapsed, interruption


def _model_result(conductor, request):
    started = conductor._kernel._clock.now()
    try:
        result = conductor._executor.run(request)
        return result, None, conductor._kernel._clock.now() - started
    except ExecutorError as error:
        return None, error, conductor._kernel._clock.now() - started


def _coordinate(conductor, task_id, future, wake):
    from plumb.kernel.execution import execution_block_reason

    repo = getattr(conductor._store, '_repo', None)
    task_version_fn = getattr(repo, 'task_version', None)
    parallel = getattr(conductor._kernel, '_parallel', None)
    has_completed_fn = getattr(parallel, 'has_completed', None)
    last_version = None
    last_clock = None
    idle_ticks = 0

    while not future.done():
        wake.clear()
        current_version = task_version_fn(task_id) if callable(task_version_fn) else None
        current_clock = conductor._kernel._clock.now()
        has_completed = bool(callable(has_completed_fn) and has_completed_fn(task_id))
        state_changed = (
            last_version is None
            or current_version is None
            or current_version != last_version
            or has_completed
            or (last_clock is not None and abs(current_clock - last_clock) >= 5.0)
        )
        if state_changed or idle_ticks >= 5:
            idle_ticks = 0
            last_clock = current_clock
            if not execution_block_reason(conductor._store, task_id):
                try:
                    conductor._supervise_active(task_id)
                    conductor.dispatch_batch(task_id, admission_guard=lambda store, work:
                        dispatch_guard(store, work, now=conductor._kernel._clock.now()))
                except (RepositoryBusy, RuntimeBusy):
                    # Transient lock contention during background coordination must never cancel the Lead.
                    pass
            last_version = task_version_fn(task_id) if callable(task_version_fn) else None
        else:
            idle_ticks += 1
        if future.done():
            break
        delay = 0.1 if state_changed else min(0.5, 0.1 * (idle_ticks + 1))
        wake.wait(delay)


def _prestage_shared_product_notes(conductor, task_id: str, result) -> tuple[str, str, bytes] | None:
    """Write immutable shared_product_notes evidence outside the SQLite write lock before publish_packet."""
    import json

    evidence = getattr(getattr(conductor, '_kernel', None), '_evidence', None)
    if evidence is None or result is None or not isinstance(getattr(result, 'output', None), dict):
        return None
    assessments = result.output.get('input_assessments')
    if not isinstance(assessments, (list, tuple)) or not assessments:
        return None
    from plumb.kernel.port_publication import has_port_bus
    from plumb.persistence.leader_inputs import list_leader_inputs

    if not has_port_bus(conductor._store, task_id):
        return None
    accepted_ids = {
        str(row.get('input_id') or '')
        for row in assessments
        if isinstance(row, dict) and row.get('disposition') in ('accepted', 'partial')
    }
    if not accepted_ids:
        return None
    try:
        all_inputs = list_leader_inputs(conductor._store, task_id)
    except Exception:
        return None
    vetted_notes: list[dict] = []
    for row in all_inputs:
        iid = str(row.get('input_id') or '')
        prior_asm = row.get('assessment') if isinstance(row.get('assessment'), dict) else {}
        disp = prior_asm.get('disposition') or row.get('disposition')
        if iid in accepted_ids or disp in ('accepted', 'partial'):
            matched_asm = next((a for a in assessments if isinstance(a, dict) and a.get('input_id') == iid), None)
            eff_disp = (matched_asm or {}).get('disposition') or disp or 'accepted'
            vetted_notes.append({
                'input_id': iid,
                'disposition': eff_disp,
                'text': str(row.get('text') or row.get('note') or ''),
                'lead_guidance': str(
                    (matched_asm or {}).get('next_step')
                    or prior_asm.get('next_step')
                    or row.get('next_step')
                    or ''
                ),
            })
    if not vetted_notes:
        return None
    doc = {
        'schema': 'shared-product-notes/v1',
        'source': 'operator_advisory',
        'trust_policy': 'advisory_lead_only_never_self_certification',
        'notes': vetted_notes,
    }
    blob = json.dumps(doc, ensure_ascii=False, indent=2).encode('utf-8')
    ref = conductor._ids.mint('notes')
    evidence.put(task_id, ref, blob, kind='shared_product_notes')
    return (task_id, ref, blob)


def _settle(conductor, report, request, result, elapsed, context, research_inputs, research_stage, *,
            allow_block=True):
    session = context['session']
    prestaged_notes = _prestage_shared_product_notes(conductor, session.task_id, result)
    prev_prestaged = getattr(conductor, '_prestaged_shared_notes', None)
    conductor._prestaged_shared_notes = prestaged_notes

    def _apply_once():
        with conductor._store.transaction(label='conductor.lead_settle') as store:
            current = store.load_session(session.session_id).record
            if current.status != statuses.SESSION_RUNNING or current.lease_owner != session.lease_owner:
                return _late_result(conductor, store, session, result, elapsed)
            if not result.stop_reason:
                execution_succeeded(store, store.load_session(session.session_id).record)
            charged, reason = settle_session_usage(
                store, session.session_id, session.task_id, result, elapsed,
                metering=conductor._metering is not None, debit_round=False,
            )
            outcome = conductor._commit_plan(
                store, session.task_id, session.session_id, result, report, reason,
                research_inputs, research_stage, context['note_count'], context['generation'],
                context['input_ids'], context['review_only'], context['results'], context['dialogue'],
                allow_block=allow_block,
            )
            remember_results(store, session, context['results'])
            remember_observation(
                store, conductor._ids, session, context['supervision'], outcome,
                review_only=context['review_only'],
            )
            outcome = replace(outcome, observed_completed=context['completed'])
            outcome = _finish_protocol(
                conductor, store, context, outcome, research_inputs, research_stage,
                allow_block=allow_block,
            )
            if charged:
                spend_round(store, session.task_id)
            task_stop_reason = None if reason == 'timeout' else reason
            finish_stopped_task(store, session.task_id, task_stop_reason)
            return outcome

    try:
        return run_settlement_write(_apply_once)
    except RepositoryBusy as error:
        raise CompletedSessionWriteBusy(error, result, elapsed, phase='settlement') from error
    finally:
        conductor._prestaged_shared_notes = prev_prestaged


def _late_result(conductor, store, session, result, elapsed):
    from plumb.workflow.conductor.loop import PlanRoundResult
    from plumb.workflow.conductor.plan_correction import release_running_correction

    release_running_correction(store, session.task_id, session.repair_of_session_id or session.session_id)
    settle_session_usage(store, session.session_id, session.task_id, result, elapsed,
                         metering=conductor._metering is not None, debit_round=False)
    store.append_event(conductor._ids.mint('evt'), {
        'kind': 'lead_late_result', 'task_id': session.task_id,
        'session_id': session.session_id, 'reason': 'The original Lead lease is no longer current.',
        'simulation': True})
    return PlanRoundResult(session.session_id, interrupted=True, plan_rejected=True,
                            reason='Historical Lead result archived without applying its plan.')


def _finish_protocol(conductor, store, context, outcome, research_inputs, research_stage, *,
                     allow_block=True):
    if getattr(outcome, 'interrupted', False):
        return outcome
    from plumb.workflow.conductor import goal

    task_id = context['session'].task_id
    state = latest_lead_format(store, task_id)
    exhausted = bool(state and state['state'] == 'exhausted')
    if (exhausted
            and not (getattr(outcome, 'malformed_model_output', False) and not allow_block)
            and (outcome.format_error or blocked_input_review(store, task_id))):
        from plumb.workflow.conductor.plan_correction import release_running_correction

        owner_session_id = context['session'].repair_of_session_id or context['session'].session_id
        release_running_correction(store, task_id, owner_session_id)
        if not conductor._input_review_has_work(task_id, store=store):
            goal.block(store, conductor._ids, task_id, state['reason'])
        outcome = replace(outcome, reason=state['reason'])
    return outcome
