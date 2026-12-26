"""Confirm cleanup from session-owned resources and their append-only receipts."""

import json

from plumb.persistence.session_resources import belongs_to_session, pending_session_resources
from plumb.persistence.session_runtime import SessionRuntime


def _collect_uncleaned_session_external_ids(
    store,
    task_id: str,
    session_id: str,
    *,
    include_applications: bool = True,
) -> list[str] | None:
    pending = pending_session_resources(
        getattr(store, '_repo', None), task_id, session_id, include_applications=include_applications,
    )
    return sorted(pending) if pending is not None else None


def _has_uncleaned_session_external_ops(
    store,
    task_id: str,
    session_id: str,
    *,
    include_applications: bool = True,
) -> bool:
    pending = _collect_uncleaned_session_external_ids(
        store, task_id, session_id, include_applications=include_applications,
    )
    return bool(pending)


def _extract_receipt_group_snapshots(source_groups) -> tuple[bool, bool, list[str]]:
    """Inspect each independent unconfirmed receipt source; any empty/untracked source vetoes immediately."""
    any_snap = False
    any_missing_snap = False
    merged_ops: list[str] = []
    for group in source_groups:
        group_has_snap = False
        group_ops: list[str] = []
        for cand in group:
            if not isinstance(cand, dict):
                continue
            if cand.get('untracked_cleanup_fault') is True:
                return True, False, []
            if 'unconfirmed_external_ops_at_receipt' in cand:
                raw = cand.get('unconfirmed_external_ops_at_receipt')
                group_ops = [str(x) for x in raw if x] if isinstance(raw, (list, tuple)) else []
                group_has_snap = True
                break
        if group_has_snap:
            if not group_ops:
                return True, False, []
            any_snap = True
            for ref in group_ops:
                if ref not in merged_ops:
                    merged_ops.append(ref)
        else:
            any_missing_snap = True
    return any_snap, any_missing_snap, merged_ops


_CLEANUP_RECEIPT_PHASES = ('native-goal', 'finished', 'result', 'settlement_busy', 'not_started')


def session_unconfirmed_cleanup_sources(
    store,
    runtime: SessionRuntime | None,
    session_id: str,
) -> tuple[bool, bool, dict | None]:
    """Return ``(fail_unconfirmed, explicit_blob_unconfirmed, fail_row)`` with strict SQLite 2VL parity."""
    repo = getattr(store, '_repo', None)
    load_fn = getattr(repo, 'load', None)
    fail_row = None
    if callable(load_fn):
        loaded = load_fn('runtime_failures', session_id)
        if isinstance(loaded, tuple) and isinstance(loaded[0], dict):
            fail_row = loaded[0]
    # 2VL parity with repository_schema.py: False, None, and missing 'cleanup_confirmed' key are all unconfirmed.
    fail_unconfirmed = isinstance(fail_row, dict) and fail_row.get('cleanup_confirmed') is not True
    explicit_blob_unconfirmed = False
    if (
        runtime is not None
        and getattr(runtime, 'evidence', None) is not None
        and callable(getattr(runtime.evidence, 'exists', None))
    ):
        for phase in _CLEANUP_RECEIPT_PHASES:
            rec = runtime.read(phase)
            if isinstance(rec, dict) and 'cleanup_confirmed' in rec and rec.get('cleanup_confirmed') is not True:
                explicit_blob_unconfirmed = True
                break
    return fail_unconfirmed, explicit_blob_unconfirmed, fail_row


def has_unreconciled_task_failure_cleanups(store, task_id: str) -> bool:
    from plumb.kernel.runtime_failures import FAILURES, is_failure_cleanup_reconciled

    list_fn = getattr(getattr(store, '_repo', None), 'list_collection', None)
    if not callable(list_fn):
        return False
    return any(
        not is_failure_cleanup_reconciled(row)
        for _, row, _ in list_fn(FAILURES, task_id=task_id, cleanup_confirmed=False)
    )


def _negative_phases(result, busy):
    return [
        phase for phase, row in (('result', result), ('settlement_busy', busy))
        if isinstance(row, dict) and 'cleanup_confirmed' in row and row['cleanup_confirmed'] is not True
    ]


def _receipt_id(row):
    return row.get('receipt_evidence_id') or row.get('last_evidence_id')


def observe_legacy_cleanup(store, evidence, task_id):
    """Remember pending resources after cancellation is durable and before cleanup."""
    from plumb.kernel.runtime_failures import FAILURES

    for sid, failure, revision in store._repo.list_collection(FAILURES, task_id=task_id, cleanup_confirmed=False):
        if 'unconfirmed_external_ops_at_receipt' in failure or 'cleanup_recheck' in failure:
            continue
        runtime = SessionRuntime(evidence, task_id, sid)
        phases = _negative_phases(runtime.read('result'), runtime.read('settlement_busy'))
        with store.transaction() as tx:
            _, rev = tx._repo.load(FAILURES, sid)
            if rev != revision:
                continue
            pending = pending_session_resources(tx._repo, task_id, sid)
            if not pending:
                continue
            # The original failure has no durable clock shared with evidence files.
            # Keep the old receipt IDs so an unchanged receipt cannot prove a new cleanup.
            prior = {ref: _receipt_id(row) for ref, row in pending.items()}
            observation = {'phases': phases, 'pending': prior}
            tx._repo.save(FAILURES, sid, {**failure, 'cleanup_recheck': observation}, rev)


def _read_receipt(evidence, task_id, ref, *, newer_than=None):
    try:
        if not ref or not evidence.exists(task_id, ref):
            return None
        body = json.loads(evidence.read_bytes(task_id, ref))
        if newer_than is not None:
            path = evidence.root / task_id / f'{ref}.blob'
            if path.stat().st_mtime_ns <= newer_than:
                return None
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or body.get('task_id') != task_id or body.get('cleanup_confirmed') is not True:
        return None
    return body


def _resource_receipt(runtime, ref, row, *, newer_than=None):
    body = _read_receipt(runtime.evidence, runtime.task_id, _receipt_id(row), newer_than=newer_than)
    if not body:
        return False
    collection, key = ref.split(':', 1)
    if collection == 'application_resources':
        return body.get('resource_id') == key and body.get('phase') == 'cleaned'
    return body.get('operation_id') == key and body.get('session_id') == runtime.session_id


def _confirmed_attempts(record):
    return {
        attempt['session_id'] for attempt in record.get('attempts') or ()
        if isinstance(attempt, dict) and attempt.get('session_id') and attempt.get('cleanup_confirmed') is True
    }


def verified_recovery_sessions(store, evidence, task_id, *, session_id=None, newer_than=None):
    """Index only the sessions that both the event and its readable receipt confirm."""
    recovered = {}
    if not callable(getattr(evidence, 'exists', None)) or not callable(getattr(store, 'list_events', None)):
        return recovered
    for event in store.list_events(task_id, kinds=('recovery',)):
        if event.get('cleanup_confirmed') is not True:
            continue
        attempts = _confirmed_attempts(event)
        if not attempts or (session_id and session_id not in attempts):
            continue
        ref = event.get('evidence_id')
        body = _read_receipt(evidence, task_id, ref, newer_than=newer_than)
        if body and body.get('evidence_id') == ref:
            for sid in attempts & _confirmed_attempts(body):
                recovered[sid] = ref
    return recovered


def _recovery_receipt(store, runtime, *, newer_than=None):
    return runtime.session_id in verified_recovery_sessions(
        store, runtime.evidence, runtime.task_id, session_id=runtime.session_id, newer_than=newer_than,
    )


def _legacy_cleanup_confirmed(store, runtime, owned, phases, failure):
    # A file mtime cannot order a database failure. Require the observed transition
    # even when an earlier result blob happens to have a comparable timestamp.
    if failure and 'unconfirmed_external_ops_at_receipt' not in failure:
        observed = failure.get('cleanup_recheck') or {}
        pending = observed.get('pending')
        if not pending or observed.get('phases') != phases:
            return False
        return all(
            ref in owned and _receipt_id(owned[ref]) != prior and _resource_receipt(runtime, ref, owned[ref])
            for ref, prior in pending.items()
        )

    root = getattr(runtime.evidence, 'root', None)
    if root is None or not phases:
        return False
    try:
        latest = max(
            (root / runtime.task_id / f'{runtime.session_id}-process-{phase}.blob').stat().st_mtime_ns
            for phase in phases
        )
    except OSError:
        return False
    if latest <= 0:
        return False
    if not failure and _recovery_receipt(store, runtime, newer_than=latest):
        return True
    return any(
        _resource_receipt(runtime, ref, row, newer_than=latest)
        for ref, row in owned.items()
        if row.get('status') == 'recovered' or '-recovery-' in str(_receipt_id(row))
        or isinstance(row.get('cleaned'), dict)
    )


def _owned_confirmed_resources(repo, task_id, session_id, include_applications):
    for _, row, _ in repo.list_collection('host_tool_calls', task_id=task_id):
        if row.get('session_id') == session_id and row.get('status') != 'finished':
            return None
    collections = ['lab_operations']
    if include_applications:
        collections.append('application_resources')
    owned = {}
    for collection in collections:
        for key, row, _ in repo.list_collection(collection, task_id=task_id):
            if row.get('cleanup_confirmed') is not True:
                return None
            if belongs_to_session(collection, row, session_id):
                owned[f'{collection}:{key}'] = row
    return owned


def _untracked_fault(*records):
    veto = ('native_goal_cleanup', 'runtime_receipt_error', 'subagent_cleanup_unconfirmed', 'host_tool_unconfirmed')
    return any(
        rec.get('error_kind') in veto or rec.get('publication_phase') == 'native-goal'
        or rec.get('untracked_cleanup_fault') is True
        for rec in records if isinstance(rec, dict)
    )


def _external_cleanup_confirmed(store, runtime, failure, include_applications):
    busy = runtime.read('settlement_busy') or {}
    result = runtime.read('result') or {}
    phases = _negative_phases(result, busy)
    if _untracked_fault(busy, busy.get('diagnostics'), result, result.get('execution_error'), failure):
        return False
    owned = _owned_confirmed_resources(store._repo, runtime.task_id, runtime.session_id, include_applications)
    if owned is None:
        return False
    groups = []
    if 'settlement_busy' in phases:
        groups.append((busy, busy.get('diagnostics')))
    if 'result' in phases:
        groups.append((result, result.get('execution_error')))
    if failure and failure.get('cleanup_confirmed') is not True:
        groups.append((failure,))
    else:
        failure = None
    has_snap, missing, refs = _extract_receipt_group_snapshots(groups)
    if has_snap:
        if not refs or any(ref not in owned for ref in refs):
            return False
        if any(_receipt_id(owned[ref]) and not _resource_receipt(runtime, ref, owned[ref]) for ref in refs):
            return False
        if not missing:
            return True
    return _legacy_cleanup_confirmed(store, runtime, owned, phases, failure)


def session_cleanup_confirmed_with_store(
    store, evidence, task_id: str, session_id: str, *,
    legacy_expired: bool = False, include_applications: bool = True,
) -> bool:
    """A retry flag alone cannot supersede a negative cleanup observation."""
    if not callable(getattr(evidence, 'exists', None)):
        return False
    if _has_uncleaned_session_external_ops(store, task_id, session_id, include_applications=include_applications):
        return False
    runtime = SessionRuntime(evidence, task_id, session_id)
    failed, negative, failure = session_unconfirmed_cleanup_sources(store, runtime, session_id)
    receipt = runtime.cleanup_receipt(legacy_expired=legacy_expired)
    basis = receipt.get('basis')
    local = receipt.get('cleanup_confirmed') is True
    if not failed and not negative:
        return local or (basis == 'legacy_unregistered' and _recovery_receipt(store, runtime))
    if not callable(getattr(getattr(store, '_repo', None), 'list_collection', None)):
        return False
    failed_local = failed and failure.get('local_process_cleanup_confirmed') is True
    if not (local or receipt.get('local_process_cleanup_confirmed') is True or failed_local):
        return False
    if not (local or basis in ('result_cleanup_unconfirmed', 'settlement_busy_cleanup_unconfirmed')
            or (basis == 'legacy_unregistered' and failed_local)):
        return False
    return _external_cleanup_confirmed(store, runtime, failure, include_applications)
