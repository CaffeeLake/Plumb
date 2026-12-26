"""SQLite repository with optimistic revision CAS and bounded dual-budget writer admission."""

import json
import os
import sqlite3
import time
import weakref
from contextlib import contextmanager
from threading import Lock, local
from pathlib import Path

from plumb.persistence.repository_schema import (
    _CAUSAL_COLLECTIONS, _CROSS_TASK_COLLECTIONS_SQL, _CURRENT_SCHEMA_REV,
    _PK_TASK_COLLECTIONS_SQL, _REQUIRED_TRIGGERS, _SCHEMA, _sql_tid_expr,
    apply_schema_migration, assert_writable_schema_supported, assert_write_version_current,
    build_causal_header_query, build_collection_query, is_schema_current as _is_schema_current,
    record_sequence_key as _record_sequence_key, sort_causal_rows as _sort_causal_rows,
)
from plumb.persistence.write_gate import (
    COMMIT_WAIT_SECONDS, WRITE_WAIT_SECONDS, commit_locked_sqlite as _commit_statement,
    execute_locked_sqlite as _lock_statement, infer_caller_label,
    is_sqlite_busy as _is_sqlite_busy, record_stage_timing, record_tx_completion,
    set_writer_stage, writer_turn,
)

READ_WAIT_SECONDS = 5.0
DEFAULT_BUSY_TIMEOUT_MS = 5000
MIN_SQLITE_VERSION = (3, 35, 0)
RECOMMENDED_SQLITE_VERSION = (3, 51, 3)
_NON_DIRTY_COLLECTIONS = frozenset({'session_leases', 'static_checker_blobs'})
_ACTIVE_TRANSACTIONS = local()


def sqlite_health_status(version_info: tuple[int, int, int] | None = None) -> dict:
    """Return structured SQLite version and WAL-reset safety diagnostics (Option 1 policy)."""
    v_info = tuple((version_info or sqlite3.sqlite_version_info)[:3])
    v_str = '.'.join(str(x) for x in v_info)
    meets_min = v_info >= MIN_SQLITE_VERSION
    meets_rec = v_info >= RECOMMENDED_SQLITE_VERSION
    advisory = (
        None if meets_rec else (
            f'SQLite {v_str} is below recommended {".".join(map(str, RECOMMENDED_SQLITE_VERSION))} '
            '(WAL-reset hazard under long multi-agent runs; official Docker ships SQLite 3.55+).'
        )
    )
    return {
        'version': v_str, 'version_info': list(v_info),
        'min_supported': '.'.join(map(str, MIN_SQLITE_VERSION)),
        'recommended': '.'.join(map(str, RECOMMENDED_SQLITE_VERSION)),
        'meets_minimum': meets_min, 'meets_recommended': meets_rec,
        'wal_reset_advisory': advisory,
        'advisory_code': None if meets_rec else 'sqlite_below_recommended',
    }

_LISTENERS_LOCK = Lock()
_CHANGE_LISTENERS: dict[str, dict[int, object]] = {}
_LISTENER_SEQ = 0


class RevisionConflict(Exception):
    """The stored revision no longer matches ``expected_revision``; reload before retry."""


def _path_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _safe_close_connection(conn: sqlite3.Connection) -> None:
    try:
        if conn.in_transaction:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        conn.close()
    except sqlite3.Error:
        pass


def _open_sqlite_connection(resolved_path: Path, *, read_only: bool, timeout_s: float) -> sqlite3.Connection:
    wait_s = max(timeout_s, READ_WAIT_SECONDS)
    if read_only:
        conn = sqlite3.connect(
            resolved_path.as_uri() + '?mode=ro', uri=True,
            isolation_level=None, timeout=wait_s, check_same_thread=False,
        )
        try:
            conn.execute('PRAGMA query_only=ON')
            conn.execute(f'PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS}')
            conn.execute('PRAGMA temp_store=MEMORY')
            conn.execute('PRAGMA cache_size=-65536')
        except BaseException:
            _safe_close_connection(conn)
            raise
        return conn
    conn = sqlite3.connect(resolved_path, isolation_level=None, timeout=wait_s, check_same_thread=False)
    try:
        conn.execute(f'PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS}')
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('PRAGMA cache_size=-65536')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.execute('PRAGMA wal_autocheckpoint=1000')
    except BaseException:
        _safe_close_connection(conn)
        raise
    return conn


class _PoolEntry:
    __slots__ = (
        'conn', 'inode', 'read_only', 'busy_timeout_ms',
        'in_use', 'closed', 'close_after_use',
        '_lock', '_finalizer', '__weakref__',
    )

    def __init__(
        self,
        conn: sqlite3.Connection,
        inode: tuple[int, int] | None,
        *,
        read_only: bool,
    ):
        self.conn = conn
        self.inode = inode
        self.read_only = read_only
        self.busy_timeout_ms = DEFAULT_BUSY_TIMEOUT_MS
        self.in_use = False
        self.closed = False
        self.close_after_use = False
        self._lock = Lock()
        self._finalizer = weakref.finalize(self, _safe_close_connection, conn)

    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            if self.in_use:
                self.close_after_use = True
                return
            self.closed = True
        self._finalizer()


class _ConnectionPool:
    """Thread-local persistent connection pool keyed by ``(resolved_path, read_only)``."""

    def __init__(self, resolved_path: Path):
        self._resolved_path = resolved_path
        self._resolved_key = str(resolved_path)
        self._local = local()
        self._entries_lock = Lock()
        self._entries: weakref.WeakSet[_PoolEntry] = weakref.WeakSet()
        self._closed = False

    def _thread_map(self) -> dict[tuple[str, bool], _PoolEntry]:
        mapping = getattr(self._local, 'conns', None)
        if mapping is None:
            mapping = {}
            self._local.conns = mapping
        return mapping

    def acquire(self, *, read_only: bool, timeout_s: float) -> tuple[_PoolEntry | None, sqlite3.Connection]:
        key = (self._resolved_key, bool(read_only))
        mapping = self._thread_map()
        current_inode = _path_identity(self._resolved_path)

        entry = mapping.get(key)
        if entry is not None:
            with entry._lock:
                stale = (
                    entry.closed
                    or entry.close_after_use
                    or (current_inode is not None and entry.inode is not None and entry.inode != current_inode)
                )
                if stale:
                    mapping.pop(key, None)
                    need_close = not entry.closed and not entry.in_use
                    if need_close:
                        entry.closed = True
                    else:
                        entry.close_after_use = True
                    old_entry = entry
                    entry = None
                elif entry.in_use:
                    # Same-thread re-entrant checkout falls back to an unpooled connection.
                    return None, self._open_unpooled(read_only=read_only, timeout_s=timeout_s)
                else:
                    entry.in_use = True
                    if entry.inode is None and current_inode is not None:
                        entry.inode = current_inode
                    old_entry = None
            if old_entry is not None and need_close:
                old_entry._finalizer()

        if entry is None:
            conn = _open_sqlite_connection(self._resolved_path, read_only=read_only, timeout_s=timeout_s)
            inode = _path_identity(self._resolved_path)
            if self._closed:
                try:
                    self._apply_busy_timeout(conn, None, timeout_s)
                except BaseException:
                    _safe_close_connection(conn)
                    raise
                return None, conn
            entry = _PoolEntry(conn, inode, read_only=read_only)
            entry.in_use = True
            with self._entries_lock:
                if self._closed:
                    entry.in_use = False
                    entry.close()
                    return None, self._open_unpooled(read_only=read_only, timeout_s=timeout_s)
                self._entries.add(entry)
            mapping[key] = entry

        try:
            self._apply_busy_timeout(entry.conn, entry, timeout_s)
        except BaseException:
            self.release(entry, broken=True)
            raise
        return entry, entry.conn

    def _open_unpooled(self, *, read_only: bool, timeout_s: float) -> sqlite3.Connection:
        conn = _open_sqlite_connection(self._resolved_path, read_only=read_only, timeout_s=timeout_s)
        try:
            self._apply_busy_timeout(conn, None, timeout_s)
        except BaseException:
            _safe_close_connection(conn)
            raise
        return conn

    @staticmethod
    def _apply_busy_timeout(conn: sqlite3.Connection, entry: _PoolEntry | None, timeout_s: float) -> None:
        target_ms = 0 if timeout_s <= 0 else int(round(timeout_s * 1000))
        if entry is None:
            if target_ms != DEFAULT_BUSY_TIMEOUT_MS:
                conn.execute(f'PRAGMA busy_timeout={target_ms}')
            return
        if entry.busy_timeout_ms != target_ms:
            conn.execute(f'PRAGMA busy_timeout={target_ms}')
            entry.busy_timeout_ms = target_ms

    def release(self, entry: _PoolEntry | None, *, broken: bool = False) -> None:
        if entry is None:
            return
        conn = entry.conn
        if not broken and conn.in_transaction:
            try:
                conn.rollback()
            except sqlite3.Error:
                broken = True
        need_close = False
        with entry._lock:
            entry.in_use = False
            if broken or entry.close_after_use or entry.closed or self._closed:
                if not entry.closed:
                    entry.closed = True
                    need_close = True
        if need_close:
            mapping = self._thread_map()
            key = (self._resolved_key, entry.read_only)
            if mapping.get(key) is entry:
                mapping.pop(key, None)
            entry._finalizer()

    def close_all(self) -> None:
        self._closed = True
        with self._entries_lock:
            entries = list(self._entries)
        for entry in entries:
            entry.close()


def register_change_listener(resolved_key: str, callback):
    """Register an in-process post-commit notification callback for a repository path."""
    global _LISTENER_SEQ
    key = str(Path(resolved_key).resolve())
    with _LISTENERS_LOCK:
        _LISTENER_SEQ += 1
        token = _LISTENER_SEQ
        _CHANGE_LISTENERS.setdefault(key, {})[token] = callback

    def unregister() -> None:
        with _LISTENERS_LOCK:
            bucket = _CHANGE_LISTENERS.get(key)
            if bucket is not None:
                bucket.pop(token, None)
                if not bucket:
                    _CHANGE_LISTENERS.pop(key, None)

    return unregister


def _bump_inproc_version(resolved_key: str, dirty_tasks: set[str]) -> None:
    """Dispatch post-commit in-process change notifications (durable versions live in SQLite)."""
    with _LISTENERS_LOCK:
        callbacks = tuple((_CHANGE_LISTENERS.get(resolved_key) or {}).values())
    if callbacks:
        frozen_tasks = frozenset(dirty_tasks)
        for callback in callbacks:
            try:
                callback(frozen_tasks)
            except Exception:
                # Listener errors must never disrupt committed repository durability.
                pass


class Repository:
    def __init__(self, path: Path):
        from plumb.persistence.provider_cooldown import capture_repo_provider_baseline

        _require_supported_sqlite()
        self.path = Path(path)
        self._resolved_path = self.path.resolve()
        self._resolved_key = str(self._resolved_path)
        self._has_created_seq = True
        capture_repo_provider_baseline(self)
        self._pool = _ConnectionPool(self._resolved_path)
        self._finalizer = weakref.finalize(self, self._pool.close_all)
        try:
            if self._resolved_path.is_file() and self._resolved_path.stat().st_size > 0:
                with self._connect(read_only=False) as db:
                    if _is_schema_current(db):
                        return
            deadline = time.monotonic() + WRITE_WAIT_SECONDS
            with writer_turn(self.path, deadline, None), self._connect(read_only=False, timeout_s=0) as db:
                assert_writable_schema_supported(db)
                _lock_statement(db, 'PRAGMA journal_mode=WAL', deadline, None)
                _lock_statement(db, 'BEGIN IMMEDIATE', deadline, None)
                if _is_schema_current(db):
                    if db.in_transaction:
                        db.rollback()
                    return
                _migrate(db, deadline)
        except BaseException:
            self._pool.close_all()
            raise

    def close(self) -> None:
        """Close all pooled SQLite connections associated with this repository."""
        pool = getattr(self, '_pool', None)
        if pool is not None:
            pool.close_all()

    @classmethod
    @contextmanager
    def read_snapshot(cls, path: Path):
        """Read an existing workspace without migrations, writer admission or recovery."""
        _require_supported_sqlite()
        path = Path(path).resolve()
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True,
                             isolation_level=None, timeout=READ_WAIT_SECONDS)
        try:
            db.execute('PRAGMA query_only=ON')
            db.execute(f'PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS}')
            db.execute('BEGIN')
            if db.execute('PRAGMA user_version').fetchone()[0] > 1:
                raise ValueError('Database schema is newer or belongs to the legacy implementation.')
            has_created_seq = any(
                row[1] == 'created_seq' for row in db.execute('PRAGMA table_info(records)').fetchall()
            )
            # A single WAL snapshot keeps sessions and their accounting in one committed view.
            yield _TransactionRepository(path, db, has_created_seq=has_created_seq)
        finally:
            try:
                if db.in_transaction:
                    db.rollback()
            finally:
                db.close()

    @contextmanager
    def _connect(self, *, read_only: bool = False, timeout_s=READ_WAIT_SECONDS):
        # isolation_level=None → explicit transaction control (BEGIN IMMEDIATE below).
        # WAL readers can briefly contend during recovery/connection teardown. Keep SQLite's
        # bounded reader wait; only writer admission uses zero timeout and our cancel polling.
        entry, db = self._pool.acquire(read_only=read_only, timeout_s=timeout_s)
        broken = False
        try:
            yield db
        except sqlite3.DatabaseError:
            broken = True
            raise
        finally:
            if entry is None:
                _safe_close_connection(db)
            else:
                self._pool.release(entry, broken=broken)

    def _active_transaction(self):
        """Return this thread's active transaction for the same database, if any."""
        transactions = getattr(_ACTIVE_TRANSACTIONS, 'stack', None)
        if not transactions:
            return None
        identity = getattr(self, '_resolved_key', None) or str(Path(self.path).resolve())
        for transaction in reversed(transactions):
            tx_identity = getattr(transaction, '_resolved_key', None) or str(Path(transaction.path).resolve())
            if tx_identity == identity:
                return transaction
        return None

    @contextmanager
    def transaction(self, *, cancelled=None, timeout_s=WRITE_WAIT_SECONDS, label: str = ''):
        """Yield a connection-bound view; admission and commit budgets stay strictly decoupled."""
        active = self._active_transaction()
        if active is not None:
            yield active
            return
        caller_label = infer_caller_label(label)
        admission_deadline = time.monotonic() + timeout_s
        committed, post_commit_callbacks = False, ()
        with writer_turn(self.path, admission_deadline, cancelled, label=caller_label) as inproc_ms, \
                self._connect(read_only=False, timeout_s=0) as db:
            begin_ms = _begin_timed_write_tx(
                self.path, db, admission_deadline, cancelled, caller_label, inproc_ms,
            )
            t_db_acquired = time.monotonic()
            transaction = _TransactionRepository(
                self.path, db, has_created_seq=bool(getattr(self, '_has_created_seq', True)), parent_repo=self,
            )
            stack = _ACTIVE_TRANSACTIONS.__dict__.setdefault('stack', [])
            stack.append(transaction)
            body_ms, commit_ms = 0.0, 0.0
            try:
                assert_write_version_current(db)
                yield transaction
                body_ms = max(0.0, (time.monotonic() - t_db_acquired) * 1000.0)
                commit_ms = _commit_timed_write_tx(
                    self.path, db, timeout_s, cancelled, caller_label, inproc_ms, begin_ms, body_ms,
                )
                committed = True
                post_commit_callbacks = tuple(transaction._post_commit_callbacks.values())
            except BaseException:
                if body_ms <= 0.0:
                    body_ms = max(0.0, (time.monotonic() - t_db_acquired) * 1000.0)
                if db.in_transaction:
                    db.rollback()
                raise
            finally:
                db_hold_ms = max(0.0, (time.monotonic() - t_db_acquired) * 1000.0)
                record_stage_timing(self.path, tx_body_ms=body_ms, db_hold_ms=db_hold_ms, label=caller_label)
                record_tx_completion(self.path, label=caller_label, inproc_wait_ms=inproc_ms,
                                     begin_immediate_ms=begin_ms, tx_body_ms=body_ms, commit_ms=commit_ms)
                stack.remove(transaction)
            if committed and transaction._dirty_any:
                _bump_inproc_version(self._resolved_key, transaction._dirty_tasks)
        if committed and post_commit_callbacks:
            _run_post_commit_callbacks(post_commit_callbacks)

    def task_version(self, task_id: str | None = None) -> int:
        """Return a durable SQLite-backed monotonic version counter across threads and processes."""
        active = self._active_transaction()
        if active is not None and active is not self:
            return active.task_version(task_id)
        with self._connect(read_only=True) as db:
            return _query_durable_task_version(db, task_id)

    def load(self, collection: str, record_id: str) -> tuple[dict, int] | None:
        """Return ``(body, revision)`` or ``None`` if the record does not exist."""
        active = self._active_transaction()
        if active is not None and active is not self:
            return active.load(collection, record_id)
        with self._connect(read_only=True) as db:
            row = db.execute(
                'SELECT body, revision FROM records WHERE collection=? AND id=?',
                (collection, record_id),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row[0]), row[1]

    def list_collection(self, collection: str, *, task_id=None, status=None,
                        work_order_id=None, work_order_task_id=None, kinds=None,
                        author=None, cleanup_confirmed: bool | None = None,
                        conversation_id=None, tool=None,
                        has_epoch: bool = False,
                        has_attempt: bool = False) -> list[tuple[str, dict, int]]:
        """Return every ``(id, body, revision)`` in ``collection`` matching predicates."""
        kinds_tuple = tuple(dict.fromkeys(kinds)) if kinds is not None else None
        if kinds_tuple is not None and not kinds_tuple:
            return []
        active = self._active_transaction()
        if active is not None and active is not self:
            return active.list_collection(
                collection, task_id=task_id, work_order_task_id=work_order_task_id,
                status=status, work_order_id=work_order_id, author=author,
                kinds=kinds_tuple, tool=tool, cleanup_confirmed=cleanup_confirmed,
                conversation_id=conversation_id, has_epoch=has_epoch, has_attempt=has_attempt,
            )
        sql, values = build_collection_query(
            collection, has_created_seq=bool(getattr(self, '_has_created_seq', True)),
            task_id=task_id, work_order_task_id=work_order_task_id, status=status,
            work_order_id=work_order_id, author=author, kinds_tuple=kinds_tuple, tool=tool,
            cleanup_confirmed=cleanup_confirmed, conversation_id=conversation_id,
            has_epoch=has_epoch, has_attempt=has_attempt,
        )
        with self._connect(read_only=True) as db:
            rows = db.execute(sql, values).fetchall()
        if collection in _CAUSAL_COLLECTIONS:
            _sort_causal_rows(rows)
        return [(row[0], json.loads(row[1]), row[2]) for row in rows]

    def find_latest_causal(self, collection: str, *, task_id=None, kinds=None,
                           author=None, session_id: str | None = None,
                           predicate=None) -> dict | None:
        """Return newest causal record matching ``predicate`` with zero wasted overflow-page reads."""
        kinds_tuple = tuple(dict.fromkeys(kinds)) if kinds is not None else None
        if kinds_tuple is not None and not kinds_tuple:
            return None
        active = self._active_transaction()
        if active is not None and active is not self:
            return active.find_latest_causal(
                collection, task_id=task_id, kinds=kinds_tuple, author=author,
                session_id=session_id, predicate=predicate,
            )
        sql, values = build_causal_header_query(
            collection, has_created_seq=bool(getattr(self, '_has_created_seq', True)),
            task_id=task_id, kinds_tuple=kinds_tuple, author=author, session_id=session_id,
        )
        with self._connect(read_only=True) as db:
            headers = db.execute(sql, values).fetchall()
            if not headers:
                return None
            _sort_causal_rows(headers)
            for header in reversed(headers):
                row = db.execute(
                    'SELECT body FROM records WHERE collection=? AND id=?',
                    (collection, header[0]),
                ).fetchone()
                if row is None:
                    continue
                body = json.loads(row[0])
                if predicate is None or predicate(body):
                    return body
        return None

    def count_collection(self, collection: str, *, task_id=None, status=None, kinds=None) -> int:
        """Return exact row count via SQLite ``COUNT(*)`` without decoding JSON bodies."""
        kinds_tuple = tuple(dict.fromkeys(kinds)) if kinds is not None else None
        if kinds_tuple is not None and not kinds_tuple:
            return 0
        active = self._active_transaction()
        if active is not None and active is not self:
            return active.count_collection(collection, task_id=task_id, status=status, kinds=kinds_tuple)
        predicates, values = ['collection=?'], [collection]
        for field, value in (('task_id', task_id), ('status', status)):
            if value is not None:
                predicates.append(f"json_extract(body, '$.{field}')=?")
                values.append(value)
        if kinds_tuple is not None:
            predicates.append("json_extract(body, '$.kind') IN (" + ','.join('?' for _ in kinds_tuple) + ')')
            values.extend(kinds_tuple)
        with self._connect(read_only=True) as db:
            row = db.execute(
                'SELECT COUNT(*) FROM records WHERE ' + ' AND '.join(predicates),
                values,
            ).fetchone()
        return int(row[0]) if row else 0

    def list_ids(self, collection: str) -> list[str]:
        """Return only record IDs without decoding JSON bodies."""
        if not isinstance(collection, str) or not collection:
            raise ValueError('collection must be a nonempty string')
        active = self._active_transaction()
        if active is not None and active is not self:
            return active.list_ids(collection)
        with self._connect(read_only=True) as db:
            rows = db.execute(
                'SELECT id FROM records WHERE collection=? ORDER BY id', (collection,)
            ).fetchall()
        return [row[0] for row in rows]

    def all_record_ids(self) -> list[str]:
        """Return every record ID across all collections in a single id-only scan."""
        active = self._active_transaction()
        if active is not None and active is not self:
            return active.all_record_ids()
        with self._connect(read_only=True) as db:
            rows = db.execute('SELECT id FROM records ORDER BY id').fetchall()
        return [row[0] for row in rows]

    def save(self, collection: str, record_id: str, body: dict, expected_revision: int) -> int:
        """Compare-and-swap write; returns the new revision (0 creates at 1; mismatch raises RevisionConflict)."""
        with self.transaction() as transaction:
            return transaction._write(collection, record_id, body, expected_revision)

    def _write(self, collection, record_id, body, expected_revision) -> int:
        new_revision, payload = expected_revision + 1, json.dumps(body)
        with self._connect(read_only=False) as db:
            if expected_revision == 0:
                try:
                    db.execute('INSERT INTO records (collection, id, revision, body) VALUES (?, ?, ?, ?)',
                               (collection, record_id, new_revision, payload))
                except sqlite3.IntegrityError:
                    raise RevisionConflict(f'{collection}/{record_id} already exists') from None
            else:
                cursor = db.execute(
                    'UPDATE records SET revision=?, body=? WHERE collection=? AND id=? AND revision=?',
                    (new_revision, payload, collection, record_id, expected_revision),
                )
                if cursor.rowcount != 1:
                    raise RevisionConflict(f'{collection}/{record_id} revision is not {expected_revision}')
        return new_revision


class _TransactionRepository(Repository):
    """An explicit transaction view, never installed on the shared repository."""

    def __init__(self, path: Path, connection: sqlite3.Connection, *,
                 has_created_seq: bool = True, parent_repo: Repository | None = None):
        self.path = Path(path)
        self._resolved_path = self.path.resolve()
        self._resolved_key = str(self._resolved_path)
        self._connection = connection
        self._has_created_seq = bool(has_created_seq)
        self._parent_repo = parent_repo
        if parent_repo is not None:
            for attr in ('_startup_ws_provider', '_startup_env_provider'):
                if hasattr(parent_repo, attr):
                    setattr(self, attr, getattr(parent_repo, attr))
        self._dirty_any = False
        self._dirty_tasks: set[str] = set()
        self._post_commit_callbacks: dict = {}

    def register_post_commit(self, key, callback) -> None:
        self._post_commit_callbacks[key] = callback

    @contextmanager
    def _connect(self, *, read_only: bool = False, timeout_s=READ_WAIT_SECONDS):
        yield self._connection

    @contextmanager
    def transaction(self, *, cancelled=None, timeout_s=WRITE_WAIT_SECONDS, label: str = ''):
        yield self

    def _write(self, collection, record_id, body, expected_revision) -> int:
        revision = super()._write(collection, record_id, body, expected_revision)
        if collection not in _NON_DIRTY_COLLECTIONS:
            self._dirty_any = True
            tid = body.get('task_id') if isinstance(body, dict) else None
            if isinstance(tid, str) and tid:
                self._dirty_tasks.add(tid)
            if collection == 'tasks' and isinstance(record_id, str) and record_id:
                self._dirty_tasks.add(record_id)
        return revision

    def task_version(self, task_id: str | None = None) -> int:
        return _query_durable_task_version(self._connection, task_id)


def _query_durable_task_version(db: sqlite3.Connection, task_id: str | None) -> int:
    try:
        if task_id is None:
            row = db.execute('SELECT dirty_seq FROM _repo_seq WHERE id = 1').fetchone()
            return int(row[0]) if row else 0
        row = db.execute(
            'SELECT r.unscoped_seq + COALESCE((SELECT t.seq FROM _task_seq t WHERE t.task_id = ?), 0) '
            'FROM _repo_seq r WHERE r.id = 1',
            (task_id,),
        ).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.OperationalError:
        row = db.execute('PRAGMA data_version').fetchone()
        return int(row[0]) if row else 0


def _require_supported_sqlite():
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        required, actual = '.'.join(map(str, MIN_SQLITE_VERSION)), '.'.join(map(str, sqlite3.sqlite_version_info))
        raise RuntimeError(
            f'Plumb requires SQLite {required} or newer; this Python runtime uses SQLite {actual}. '
            'Upgrade the Python runtime linked to SQLite before opening a Plumb repository. '
            'The database has not been opened or modified.'
        )


def _run_post_commit_callbacks(callbacks) -> None:
    first_error: BaseException | None = None
    for callback in callbacks:
        try:
            callback()
        except BaseException as exc:
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error


def _begin_timed_write_tx(path, db, deadline, cancelled, caller_label: str, inproc_ms: float) -> float:
    t0, ok = time.monotonic(), False
    try:
        _lock_statement(db, 'BEGIN IMMEDIATE', deadline, cancelled,
                        path=path, caller_label=caller_label, timings={'inproc_wait_ms': inproc_ms})
        ok = True
    finally:
        begin_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
        if ok:
            set_writer_stage(path, 'tx_body', begin_immediate_ms=begin_ms)
        else:
            record_stage_timing(path, begin_immediate_ms=begin_ms, label=caller_label)
    return begin_ms


def _commit_timed_write_tx(path, db, timeout_s: float, cancelled, caller_label: str,
                           inproc_ms: float, begin_ms: float, body_ms: float) -> float:
    t0, ok = time.monotonic(), False
    set_writer_stage(path, 'commit')
    deadline = t0 + min(COMMIT_WAIT_SECONDS, max(0.0, float(timeout_s)))
    try:
        _commit_statement(db, deadline, cancelled, path=path, caller_label=caller_label,
                          timings={'inproc_wait_ms': inproc_ms, 'begin_immediate_ms': begin_ms, 'tx_body_ms': body_ms})
        ok = True
    finally:
        commit_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
        if ok:
            set_writer_stage(path, 'done', commit_ms=commit_ms)
        else:
            record_stage_timing(path, tx_body_ms=body_ms, commit_ms=commit_ms, label=caller_label)
    return commit_ms


def _migrate(db, deadline=None):
    """Stamp or heal the rewrite schema once; never downgrade newer schemas or legacy Plume DBs."""
    try:
        apply_schema_migration(db)
        _commit_statement(db, time.monotonic() + WRITE_WAIT_SECONDS if deadline is None else deadline, None)
    except BaseException:
        db.rollback()
        raise
