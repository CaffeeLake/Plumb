"""Bounded, cancellable writer admission and stage diagnostics shared in this process."""

from collections import deque
from contextlib import contextmanager
from pathlib import Path
import sys
from threading import Event, Lock, get_ident
import time

WRITE_WAIT_SECONDS = 30.0
COMMIT_WAIT_SECONDS = 10.0
POLL_SECONDS = 0.05
SLOW_TX_THRESHOLD_MS = 250.0
_REGISTRY_LOCK = Lock()
_GATES = {}
_SKIP_CALLER_FILES = frozenset({
    'write_gate.py', 'repository.py', 'repository_schema.py', 'store.py', 'contextlib.py',
})


class RepositoryBusy(TimeoutError):
    """Raised when writer admission or bounded commit retry exceeds its deadline."""

    def __init__(self, message: str, *, diagnostics: dict | None = None):
        super().__init__(message)
        self.diagnostics = dict(diagnostics) if isinstance(diagnostics, dict) else {}


def is_sqlite_busy(error: BaseException) -> bool:
    import sqlite3

    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, 'sqlite_errorcode', None)
    if isinstance(code, int) and (code & 0xFF) in (
        getattr(sqlite3, 'SQLITE_BUSY', 5),
        getattr(sqlite3, 'SQLITE_LOCKED', 6),
    ):
        return True
    msg = str(error).lower()
    return any(
        tok in msg
        for tok in ('database is locked', 'database table is locked', 'database schema is locked')
    )


def is_transient_storage_busy(error: BaseException) -> bool:
    """Return True only for transient lock/FD contention (never SQLITE_READONLY, EROFS, or ENOSPC)."""
    import errno
    import sqlite3
    from plumb.persistence.source_runtime import RuntimeBusy

    if isinstance(error, (RepositoryBusy, RuntimeBusy)):
        return True
    if is_sqlite_busy(error):
        return True
    if isinstance(error, (sqlite3.Error, TimeoutError)):
        return False
    if isinstance(error, OSError):
        return error.errno in {
            errno.EAGAIN,
            errno.EWOULDBLOCK,
            errno.EINTR,
            errno.EBUSY,
            errno.EMFILE,
            errno.ENFILE,
        }
    return False


def execute_locked_sqlite(db, statement: str, deadline: float, cancelled, *, path=None,
                          caller_label: str = '', timings: dict | None = None) -> None:
    import sqlite3

    t0 = time.monotonic()
    while True:
        cur = {**(timings or {}), 'begin_immediate_ms': max(0.0, (time.monotonic() - t0) * 1000.0)}
        check_wait(deadline, cancelled, stage='begin_immediate', path=path, caller_label=caller_label, timings=cur)
        try:
            db.execute(statement)
            return
        except sqlite3.OperationalError as error:
            if not is_sqlite_busy(error):
                raise
        cur = {**(timings or {}), 'begin_immediate_ms': max(0.0, (time.monotonic() - t0) * 1000.0)}
        check_wait(deadline, cancelled, stage='begin_immediate', path=path, caller_label=caller_label, timings=cur)
        rem = deadline - time.monotonic()
        if rem > 0:
            time.sleep(min(POLL_SECONDS, rem))


def commit_locked_sqlite(db, deadline: float, cancelled, *, path=None,
                         caller_label: str = '', timings: dict | None = None) -> None:
    import sqlite3

    t0 = time.monotonic()
    while True:
        if cancelled is not None and cancelled():
            raise InterruptedError('Repository write wait cancelled before transaction commit.')
        try:
            db.commit()
            return
        except sqlite3.OperationalError as error:
            if not is_sqlite_busy(error):
                raise
        cur = {**(timings or {}), 'commit_wait_ms': max(0.0, (time.monotonic() - t0) * 1000.0)}
        check_wait(deadline, cancelled, stage='commit', path=path, caller_label=caller_label, timings=cur)
        rem = deadline - time.monotonic()
        if rem > 0:
            time.sleep(min(POLL_SECONDS, rem))
        cur = {**(timings or {}), 'commit_wait_ms': max(0.0, (time.monotonic() - t0) * 1000.0)}
        check_wait(deadline, cancelled, stage='commit', path=path, caller_label=caller_label, timings=cur)


def infer_caller_label(explicit: str = '') -> str:
    if explicit:
        return explicit
    try:
        frame = sys._getframe(1)
        for _ in range(10):
            if frame is None:
                break
            fname = Path(frame.f_code.co_filename).name
            if fname not in _SKIP_CALLER_FILES:
                return f'{fname}:{frame.f_lineno}:{frame.f_code.co_name}'
            frame = frame.f_back
    except ValueError:
        pass
    return 'repository.transaction'


class _Waiter:
    __slots__ = ('event', 'tid', 'enqueued_at', 'granted', 'cancelled', 'label')

    def __init__(self, tid: int, enqueued_at: float, label: str = ''):
        self.event = Event()
        self.tid = tid
        self.enqueued_at = enqueued_at
        self.granted = False
        self.cancelled = False
        self.label = label


class _Gate:
    def __init__(self):
        self.lock = Lock()
        self.queue = deque()
        self.owner = None
        self.owner_label = ''
        self.owner_stage = ''
        self.owner_acquired_at = None
        self.owner_db_acquired_at = None
        self.last_wait_ms = 0.0
        self.last_hold_ms = 0.0
        self.last_owner_label = ''
        self.max_wait_ms = 0.0
        self.max_hold_ms = 0.0
        self.max_hold_label = ''
        self.last_gate_hold_ms = 0.0
        self.max_gate_hold_ms = 0.0
        self.max_gate_hold_label = ''
        self.last_tx_body_ms = 0.0
        self.max_tx_body_ms = 0.0
        self.last_begin_immediate_ms = 0.0
        self.max_begin_immediate_ms = 0.0
        self.last_commit_ms = 0.0
        self.max_commit_ms = 0.0
        self.total_acquisitions = 0
        self.busy_timeouts = 0
        self.last_timeout_stage = ''
        self.recent_slow_txs = deque(maxlen=8)


def _gate_for(path):
    key = str(Path(path).resolve())
    with _REGISTRY_LOCK:
        return _GATES.setdefault(key, _Gate())


def _holder_snapshot_locked(gate: _Gate, now: float) -> tuple[dict | None, dict | None]:
    active = None
    if gate.owner is not None:
        held_ms = (
            round(max(0.0, (now - gate.owner_acquired_at) * 1000.0), 2)
            if gate.owner_acquired_at is not None else 0.0
        )
        db_held_ms = (
            round(max(0.0, (now - gate.owner_db_acquired_at) * 1000.0), 2)
            if gate.owner_db_acquired_at is not None else 0.0
        )
        active = {
            'tid': gate.owner,
            'label': gate.owner_label or 'unknown',
            'stage': gate.owner_stage or 'inproc_gate',
            'held_ms': held_ms,
            'gate_held_ms': held_ms,
            'db_held_ms': db_held_ms,
        }
    last = (
        {'label': gate.last_owner_label, 'hold_ms': round(gate.last_hold_ms, 2)}
        if gate.last_owner_label or gate.last_hold_ms > 0
        else None
    )
    return active, last


def gate_diagnostics(path) -> dict:
    """Return lightweight in-process lock wait/hold/stage diagnostics without touching disk."""
    gate = _gate_for(path)
    now = time.monotonic()
    with gate.lock:
        active, _last = _holder_snapshot_locked(gate, now)
        return {
            'last_wait_ms': round(gate.last_wait_ms, 2),
            'last_hold_ms': round(gate.last_hold_ms, 2),
            'last_owner_label': gate.last_owner_label,
            'max_wait_ms': round(gate.max_wait_ms, 2),
            'max_hold_ms': round(gate.max_hold_ms, 2),
            'max_hold_label': gate.max_hold_label,
            'last_gate_hold_ms': round(gate.last_gate_hold_ms, 2),
            'max_gate_hold_ms': round(gate.max_gate_hold_ms, 2),
            'max_gate_hold_label': gate.max_gate_hold_label,
            'last_tx_body_ms': round(gate.last_tx_body_ms, 2),
            'max_tx_body_ms': round(gate.max_tx_body_ms, 2),
            'last_begin_immediate_ms': round(gate.last_begin_immediate_ms, 2),
            'max_begin_immediate_ms': round(gate.max_begin_immediate_ms, 2),
            'last_commit_ms': round(gate.last_commit_ms, 2),
            'max_commit_ms': round(gate.max_commit_ms, 2),
            'total_acquisitions': gate.total_acquisitions,
            'busy_timeouts': gate.busy_timeouts,
            'last_timeout_stage': gate.last_timeout_stage,
            'queue_depth': len(gate.queue),
            'active_holder': active,
            'recent_slow_txs': list(gate.recent_slow_txs),
        }


def record_stage_timing(path, *, begin_immediate_ms: float | None = None,
                        tx_body_ms: float | None = None, commit_ms: float | None = None,
                        db_hold_ms: float | None = None, label: str = '') -> None:
    gate = _gate_for(path)
    with gate.lock:
        if begin_immediate_ms is not None:
            gate.last_begin_immediate_ms = begin_immediate_ms
            if begin_immediate_ms > gate.max_begin_immediate_ms:
                gate.max_begin_immediate_ms = begin_immediate_ms
        if tx_body_ms is not None:
            gate.last_tx_body_ms = tx_body_ms
            if tx_body_ms > gate.max_tx_body_ms:
                gate.max_tx_body_ms = tx_body_ms
        if commit_ms is not None:
            gate.last_commit_ms = commit_ms
            if commit_ms > gate.max_commit_ms:
                gate.max_commit_ms = commit_ms
        if db_hold_ms is not None:
            gate.last_hold_ms = db_hold_ms
            gate.last_owner_label = label or gate.owner_label
            if db_hold_ms > gate.max_hold_ms:
                gate.max_hold_ms = db_hold_ms
                gate.max_hold_label = label or gate.owner_label


def set_writer_stage(path, stage: str, *, begin_immediate_ms: float | None = None,
                     commit_ms: float | None = None) -> None:
    gate = _gate_for(path)
    tid = get_ident()
    now = time.monotonic()
    with gate.lock:
        if gate.owner == tid:
            gate.owner_stage = stage
            if stage == 'tx_body' and gate.owner_db_acquired_at is None:
                gate.owner_db_acquired_at = now
        if begin_immediate_ms is not None:
            gate.last_begin_immediate_ms = begin_immediate_ms
            if begin_immediate_ms > gate.max_begin_immediate_ms:
                gate.max_begin_immediate_ms = begin_immediate_ms
        if commit_ms is not None:
            gate.last_commit_ms = commit_ms
            if commit_ms > gate.max_commit_ms:
                gate.max_commit_ms = commit_ms


def record_tx_completion(path, *, label: str, inproc_wait_ms: float,
                         begin_immediate_ms: float, tx_body_ms: float, commit_ms: float) -> None:
    db_hold_ms = tx_body_ms + commit_ms
    gate_hold_ms = begin_immediate_ms + db_hold_ms
    if db_hold_ms < SLOW_TX_THRESHOLD_MS and gate_hold_ms < SLOW_TX_THRESHOLD_MS:
        return
    gate = _gate_for(path)
    with gate.lock:
        gate.recent_slow_txs.append({
            'label': label or 'unknown',
            'inproc_wait_ms': round(inproc_wait_ms, 2),
            'begin_immediate_ms': round(begin_immediate_ms, 2),
            'tx_body_ms': round(tx_body_ms, 2),
            'commit_wait_ms': round(commit_ms, 2),
            'hold_ms': round(db_hold_ms, 2),
            'db_hold_ms': round(db_hold_ms, 2),
            'gate_hold_ms': round(gate_hold_ms, 2),
        })


def _build_busy_error(stage: str, *, path=None, caller_label: str = '',
                      timings: dict | None = None) -> RepositoryBusy:
    diagnostics: dict = {
        'failed_stage': stage,
        'transaction_started': stage == 'commit',
    }
    if caller_label:
        diagnostics['caller_label'] = caller_label
    if timings:
        for key, val in timings.items():
            if val is not None:
                diagnostics[key] = round(float(val), 2) if isinstance(val, float) else val
    holder_suffix = ''
    if path is not None:
        gate = _gate_for(path)
        now = time.monotonic()
        with gate.lock:
            gate.busy_timeouts += 1
            gate.last_timeout_stage = stage
            diagnostics['queue_depth'] = len(gate.queue)
            active, last = _holder_snapshot_locked(gate, now)
            if active is not None and active.get('tid') != get_ident():
                diagnostics['active_holder'] = active
                holder_suffix = (
                    f" [holder={active['label']} stage={active['stage']} "
                    f"held={active['held_ms']:.0f}ms]"
                )
            if last is not None:
                diagnostics['last_holder'] = last
    if stage == 'commit':
        msg = (
            'Repository write lock remained busy during COMMIT and rolled back '
            f'(transaction_started=True).{holder_suffix}'
        )
    else:
        msg = f'Repository write lock remained busy; no transaction was started.{holder_suffix}'
    return RepositoryBusy(msg, diagnostics=diagnostics)


def check_wait(deadline, cancelled, *, stage: str = 'inproc_gate', path=None,
               caller_label: str = '', timings: dict | None = None):
    if cancelled is not None and cancelled():
        phase_word = 'commit' if stage == 'commit' else 'start'
        raise InterruptedError(f'Repository write wait cancelled before transaction {phase_word}.')
    if time.monotonic() >= deadline:
        raise _build_busy_error(stage, path=path, caller_label=caller_label, timings=timings)


def _handoff_locked(gate: _Gate, now: float) -> None:
    while gate.queue:
        nxt = gate.queue.popleft()
        if nxt.cancelled:
            continue
        nxt.granted = True
        gate.owner = nxt.tid
        gate.owner_label = nxt.label
        gate.owner_stage = 'begin_immediate'
        gate.owner_acquired_at = now
        wait_ms = max(0.0, (now - nxt.enqueued_at) * 1000.0)
        gate.last_wait_ms = wait_ms
        if wait_ms > gate.max_wait_ms:
            gate.max_wait_ms = wait_ms
        gate.total_acquisitions += 1
        nxt.event.set()
        return


@contextmanager
def writer_turn(path, deadline, cancelled, *, label: str = ''):
    # Cancellation callbacks may read the repository; never run them under the gate lock.
    resolved_label = label or infer_caller_label()
    t0 = time.monotonic()
    check_wait(deadline, cancelled, stage='inproc_gate', path=path, caller_label=resolved_label)
    gate = _gate_for(path)
    tid = get_ident()
    waiter = None
    with gate.lock:
        if gate.owner == tid:
            raise RuntimeError('Nested writes must use the yielded transaction repository.')
        if gate.owner is None and not gate.queue:
            gate.owner = tid
            gate.owner_label = resolved_label
            gate.owner_stage = 'begin_immediate'
            gate.owner_acquired_at = t0
            gate.last_wait_ms = 0.0
            gate.total_acquisitions += 1
        else:
            waiter = _Waiter(tid, t0, resolved_label)
            gate.queue.append(waiter)
    try:
        if waiter is not None:
            _acquire(waiter, deadline, cancelled, path=path, caller_label=resolved_label, enqueued_at=t0)
        yield max(0.0, (time.monotonic() - t0) * 1000.0)
    finally:
        end = time.monotonic()
        with gate.lock:
            if waiter is not None and not waiter.granted:
                waiter.cancelled = True
                wait_ms = max(0.0, (end - waiter.enqueued_at) * 1000.0)
                gate.last_wait_ms = wait_ms
                if wait_ms > gate.max_wait_ms:
                    gate.max_wait_ms = wait_ms
                try:
                    gate.queue.remove(waiter)
                except ValueError:
                    pass
            if gate.owner == tid:
                if gate.owner_acquired_at is not None:
                    gate_hold_ms = max(0.0, (end - gate.owner_acquired_at) * 1000.0)
                    gate.last_gate_hold_ms = gate_hold_ms
                    if gate_hold_ms > gate.max_gate_hold_ms:
                        gate.max_gate_hold_ms = gate_hold_ms
                        gate.max_gate_hold_label = gate.owner_label
                gate.owner = None
                gate.owner_label = ''
                gate.owner_stage = ''
                gate.owner_acquired_at = None
                gate.owner_db_acquired_at = None
                _handoff_locked(gate, end)


def _acquire(waiter: _Waiter, deadline, cancelled, *, path=None, caller_label: str = '',
             enqueued_at: float | None = None):
    while True:
        wait_ms = max(0.0, (time.monotonic() - (enqueued_at or waiter.enqueued_at)) * 1000.0)
        timings = {'inproc_wait_ms': wait_ms}
        if waiter.granted:
            check_wait(deadline, cancelled, stage='inproc_gate', path=path,
                       caller_label=caller_label, timings=timings)
            return
        check_wait(deadline, cancelled, stage='inproc_gate', path=path,
                   caller_label=caller_label, timings=timings)
        remaining = max(0.0, deadline - time.monotonic())
        timeout = min(POLL_SECONDS, remaining) if cancelled is not None else remaining
        waiter.event.wait(timeout)


SETTLEMENT_WRITE_ATTEMPTS = 3
SETTLEMENT_RETRY_BACKOFF_S = (0.5, 1.5)


def run_settlement_write(action, *, attempts: int = SETTLEMENT_WRITE_ATTEMPTS,
                         backoffs: tuple[float, ...] = SETTLEMENT_RETRY_BACKOFF_S,
                         on_retry=None):
    """Retry an idempotent post-execution local settlement write without discarding real usage."""
    last_error = None
    total = max(1, int(attempts))
    for idx in range(total):
        try:
            return action()
        except RepositoryBusy as error:
            last_error = error
            if idx + 1 >= total:
                break
            if callable(on_retry):
                on_retry()
            delay = backoffs[min(idx, len(backoffs) - 1)] if backoffs else 0.25
            if delay > 0:
                time.sleep(delay)
    raise last_error


def run_tool_db_transaction(store, action, *, timeout_s: float = 5.0, attempts: int = 2,
                            backoff_s: float = 0.25, cancelled=None, label: str = ''):
    """Run a bounded pre-invoke / pure-DB dynamic tool transaction with short retry."""
    last_error = None
    total = max(1, int(attempts))
    for idx in range(total):
        if cancelled is not None and cancelled():
            raise InterruptedError('Repository write wait cancelled before transaction start.')
        try:
            with store.transaction(timeout_s=timeout_s, cancelled=cancelled, label=label) as tx:
                return action(tx)
        except RepositoryBusy as error:
            last_error = error
            if idx + 1 >= total:
                break
            if cancelled is not None and cancelled():
                raise InterruptedError('Repository write wait cancelled before transaction start.')
            if backoff_s > 0:
                time.sleep(backoff_s)
    raise last_error


def tool_busy_response(reason: str = '', **extra) -> dict:
    """Structured non-deterministic busy payload allowing an in-flight model turn to retry."""
    detail = reason or 'Local state store is temporarily busy; retry this tool call shortly.'
    return {
        'status': 'failed',
        'code': 'repository_busy',
        'retryable': True,
        'deterministic': False,
        'remote_call_started': False,
        'cleanup_confirmed': True,
        'reason': detail,
        'error': detail,
        **extra,
    }
