"""Shared admission and accounting for Lead and expert sessions."""

from plumb.kernel import statuses
from plumb.kernel.ledger import BudgetLedger
from plumb.kernel.store import Stored


def execution_block_reason(store, task_id: str) -> str | None:
    task = store.load_task(task_id).record
    if task.status != statuses.RUNNING:
        return f'Task is {task.status}; execution is stopped.'
    for decision in reversed(store.list_decisions(task_id, author='operator')):
        action = decision.get('disposition')
        if decision.get('by') == 'operator' and action in ('approved', 'rejected', 'stopped'):
            return None if action == 'approved' else f'Operator {action}; execution is stopped.'
    return None


def charge_session(store, task_id: str, result, elapsed: float | None) -> str | None:
    """Charge known usage before judging output and retain any measurement gaps separately."""
    loaded = store.load_budget(task_id)
    body, revision = loaded if loaded is not None else (BudgetLedger().as_dict(), 0)
    usage = result.usage
    counts = [value for value in (usage.input_tokens, usage.output_tokens) if value is not None]
    tokens = sum(counts) if counts else None
    ledger = BudgetLedger.from_dict(body, store.load_task(task_id).record.budget).spend(
        tokens=tokens, cost_usd=usage.cost_usd, wall_clock_s=elapsed,
        tokens_complete=usage.complete and len(counts) == 2,
    )
    store.save_budget(task_id, ledger.as_dict(), revision)
    if result.stop_reason:
        return result.stop_reason
    return None


def spend_round(store, task_id: str) -> None:
    loaded = store.load_budget(task_id)
    body, revision = loaded if loaded is not None else (BudgetLedger().as_dict(), 0)
    ledger = BudgetLedger.from_dict(body, store.load_task(task_id).record.budget).spend(rounds=1)
    store.save_budget(task_id, ledger.as_dict(), revision)


def finish_stopped_task(store, task_id: str, reason: str | None = None) -> None:
    from plumb.kernel.attempt_execution import has_unreconciled_task_failure_cleanups

    task = store.load_task(task_id)
    if task.record.status in (statuses.CANCELLING, statuses.PAUSING):
        if any(s.record.task_id == task_id for s in store.list_inflight_sessions()):
            return  # Keep the slot until the executor confirms that its process group exited.
        resources = store._repo.list_collection('application_resources', task_id=task_id)
        if any(row.get('task_id') == task_id and row.get('cleanup_confirmed') is not True
               for _identifier, row, _revision in resources):
            return
        lab = store._repo.list_collection('lab_operations', task_id=task_id, cleanup_confirmed=False)
        if any(row.get('task_id') == task_id and row.get('cleanup_confirmed') is not True for _, row, _ in lab):
            return
        if has_unreconciled_task_failure_cleanups(store, task_id):
            return
        status = statuses.PAUSED if task.record.status == statuses.PAUSING else statuses.CANCELLED
    elif task.record.status != statuses.RUNNING:
        return
    else:
        if reason:
            status = statuses.BLOCKED
        else:
            return
    store.save_task(Stored(task.record.with_status(status), task.revision))


def settle_session_usage(store, session_id, task_id, result, elapsed, *, unstarted=False,
                         metering=True, debit_round=True):
    """A single transaction owns charging, usage publication and the settled marker."""
    if store._repo.load('session_accounting', session_id) is not None:
        return False, 'Session accounting was already settled.'
    reason = charge_session(store, task_id, result, elapsed)
    if not unstarted and debit_round:
        spend_round(store, task_id)
    store._repo.save('session_accounting', session_id, {
        'task_id': task_id, 'round_debited': not unstarted, 'usage': result.usage.as_dict(),
        'elapsed_s': elapsed,
    }, 0)
    if metering and store._repo.load('usage_records', session_id) is None:
        from plumb.metering.store import MeteringStore

        MeteringStore(store._repo).append(session_id, task_id, result.usage)
    return True, reason


def is_zero_unstarted_result_receipt(result_receipt: dict | None) -> bool:
    if not isinstance(result_receipt, dict):
        return False
    if result_receipt.get('stop_reason') not in ('executor_error', 'cancelled', 'timeout'):
        return False
    raw_usage = result_receipt.get('usage')
    if not isinstance(raw_usage, dict):
        return False
    return (
        (raw_usage.get('input_tokens') or 0) == 0
        and (raw_usage.get('output_tokens') or 0) == 0
        and (raw_usage.get('cached_input_tokens') or 0) == 0
    )


def recovered_session_usage(result_receipt: dict | None, lifecycle: dict | None, role: str):
    """Derive ``(UsageRecord, elapsed_s, unstarted)`` from durable ``SessionRuntime`` receipts."""
    from plumb.contracts.executor import UsageRecord

    explicit_not_started = (
        role != 'deployment'
        and isinstance(lifecycle, dict)
        and lifecycle.get('terminal_state') == 'not_started'
        and lifecycle.get('process_started') is False
        and lifecycle.get('cleanup_confirmed') is True
    )
    unstarted = bool(
        explicit_not_started
        and (result_receipt is None or is_zero_unstarted_result_receipt(result_receipt))
    )
    if unstarted:
        usage = UsageRecord(input_tokens=0, cached_input_tokens=0, output_tokens=0,
                            cost_usd=0.0, complete=True)
        return usage, 0.0, True
    if isinstance(result_receipt, dict) and isinstance(result_receipt.get('usage'), dict):
        usage = UsageRecord.from_dict(result_receipt['usage'])
    elif role in ('analysis', 'deployment'):
        usage = UsageRecord(input_tokens=0, cached_input_tokens=0, output_tokens=0,
                            cost_usd=0.0, complete=True)
    else:
        usage = UsageRecord()
    elapsed = result_receipt.get('elapsed_s') if isinstance(result_receipt, dict) else None
    return usage, elapsed, False
