"""Persistent operator invocations, consumed by a worker or an API-owned background thread."""

import json
from pathlib import Path
from threading import Event, Lock, Thread

from plumb.kernel import statuses
from plumb.kernel.execution import execution_block_reason
from plumb.persistence.task_owner import task_owner
from plumb.persistence.source_runtime import RuntimeBusy
from plumb.persistence.write_gate import RepositoryBusy, run_settlement_write
from plumb.contracts.scheduling import SchedulingPolicy
from plumb.persistence.conversation_actions import action_for_dispatch, acknowledge_dispatch

REQUESTS = 'dispatch_requests'
ACTIVE = frozenset({'queued', 'running', 'cancelling', 'pausing'})
_RECONCILABLE_INFLIGHT = frozenset({'running', 'pausing', 'cancelling'})


def dispatch_needs_settlement(request: dict) -> bool:
    return request.get('status') in _RECONCILABLE_INFLIGHT and request.get('settled') is not True


def task_dispatch_lock(store, task_id):
    return task_owner(store, task_id)


class PersistentScheduler:
    def __init__(self, *, store, ids, dispatch, product_id, scheduling=None):
        self.store, self.ids, self.dispatch = store, ids, dispatch
        self.product_id = product_id
        self._stop = Event()
        self._threads = []
        self.scheduling = scheduling or SchedulingPolicy()
        self._coordinators = {}
        self._owned_tasks = {}
        self._pending_finals = {}
        self._coordinator_lock = Lock()

    def _pending_final_dir(self) -> Path | None:
        root = getattr(self.store, 'sessions_root', None)
        if not root:
            return None
        return Path(root) / '.tasks'

    def _pending_final_path(self, identifier: str) -> Path | None:
        directory = self._pending_final_dir()
        if directory is None:
            return None
        return directory / f'{identifier}.pending_final.json'

    def _write_pending_final(self, identifier: str, payload: dict) -> None:
        with self._coordinator_lock:
            self._pending_finals[identifier] = dict(payload)
        path = self._pending_final_path(identifier)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f'.{identifier}.tmp')
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            tmp.replace(path)
        except OSError:
            pass

    def _remove_pending_final(self, identifier: str) -> None:
        with self._coordinator_lock:
            self._pending_finals.pop(identifier, None)
        path = self._pending_final_path(identifier)
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def clear_pending_finals_for_task(self, task_id: str) -> None:
        for identifier, payload in list(self._iter_pending_finals(task_id=task_id)):
            if payload.get('task_id') == task_id:
                self._remove_pending_final(identifier)

    def _iter_pending_finals(self, *, task_id: str | None = None, invocation_id: str | None = None):
        items: dict[str, dict] = {}
        disk_ids: set[str] = set()
        directory = self._pending_final_dir()
        has_disk_dir = directory is not None
        if directory is not None and directory.is_dir():
            try:
                for entry in sorted(directory.glob('*.pending_final.json')):
                    try:
                        body = json.loads(entry.read_text(encoding='utf-8'))
                    except (OSError, ValueError):
                        continue
                    if isinstance(body, dict) and body.get('invocation_id'):
                        ident_str = str(body['invocation_id'])
                        items[ident_str] = body
                        disk_ids.add(ident_str)
            except OSError:
                pass
        stale_mem_ids: list[str] = []
        with self._coordinator_lock:
            for ident, body in list(self._pending_finals.items()):
                if ident in items:
                    continue
                if has_disk_dir and ident not in disk_ids:
                    stale_mem_ids.append(ident)
                else:
                    items[ident] = dict(body)
        if stale_mem_ids:
            repo = getattr(self.store, '_repo', None)
            load_fn = getattr(repo, 'load', None)
            for ident in stale_mem_ids:
                keep_mem = True
                if callable(load_fn):
                    try:
                        loaded = load_fn(REQUESTS, ident)
                        if loaded is None or not dispatch_needs_settlement(loaded[0]):
                            keep_mem = False
                    except Exception:
                        keep_mem = True
                if keep_mem:
                    with self._coordinator_lock:
                        if ident in self._pending_finals:
                            items[ident] = dict(self._pending_finals[ident])
                else:
                    with self._coordinator_lock:
                        self._pending_finals.pop(ident, None)
        out = []
        for ident, body in items.items():
            if body.get('product_id') not in (None, self.product_id):
                continue
            if invocation_id is not None and ident != invocation_id:
                continue
            if task_id is not None and body.get('task_id') != task_id:
                continue
            out.append((ident, body))
        out.sort(key=lambda pair: int(pair[0].removeprefix('dispatch-')) if pair[0].startswith('dispatch-') and pair[0].removeprefix('dispatch-').isdigit() else 0)
        return out

    @staticmethod
    def _slim_dispatch_result(task_id: str, result):
        slim_result = result
        if isinstance(result, dict) and (
            len(result) > 12
            or any(isinstance(v, (list, dict)) and len(v) > 16 for v in result.values())
            or any(isinstance(v, str) and len(v) > 2048 for v in result.values())
        ):
            slim_result = {
                'task_id': task_id,
                'status': result.get('status'),
                'converged': result.get('converged'),
                'summary_only': True,
            }
        return slim_result

    @staticmethod
    def _resolve_final_record(store, current: dict, task_id: str, *, dispatch_state: str,
                              dispatch_error: str | None, slim_result,
                              exit_task_status: str | None = None,
                              waiting_at_exit: bool | None = None) -> dict:
        loaded_task = store.load_task(task_id)
        if loaded_task is None and exit_task_status is None:
            return {
                **current,
                'status': dispatch_state if dispatch_state == 'failed' else 'failed',
                'result': slim_result,
                'error': dispatch_error or 'Task record unavailable during final reconciliation.',
                'waiting': False,
                'settled': True,
            }
        task_status = loaded_task.record.status if loaded_task is not None else exit_task_status
        effective_status = task_status
        if (
            waiting_at_exit is False
            and exit_task_status in (
                statuses.PAUSING, statuses.PAUSED, statuses.BLOCKED,
                statuses.BUDGET_EXHAUSTED, statuses.CANCELLING, statuses.CANCELLED,
                statuses.COMPLETED,
            )
            and task_status == statuses.RUNNING
        ):
            effective_status = exit_task_status
        final_state = dispatch_state
        if current['status'] == 'cancelling' or effective_status == statuses.CANCELLED:
            final_state = 'cancelled' if effective_status == statuses.CANCELLED else 'blocked'
        if effective_status in (statuses.BLOCKED, statuses.BUDGET_EXHAUSTED, statuses.CANCELLING):
            final_state = 'blocked'
        if effective_status in (statuses.PAUSING, statuses.PAUSED):
            final_state = effective_status
        work = store.list_work_orders(task_id)
        active = any(
            row.record.status in (statuses.PENDING, statuses.RUNNING, statuses.WAITING)
            for row in work
        )
        can_requeue_wait = waiting_at_exit is not False
        waiting = bool(can_requeue_wait and effective_status == statuses.RUNNING and dispatch_error is None and active)
        if waiting:
            final_state = 'queued'
        return {
            **current,
            'status': final_state,
            'result': slim_result,
            'error': dispatch_error,
            'waiting': waiting,
            'settled': not waiting,
        }

    def _register_remove_pending_final_post_commit(self, tx_store, identifier: str) -> None:
        repo = getattr(tx_store, '_repo', None)
        if repo is not None and hasattr(repo, 'register_post_commit'):
            repo.register_post_commit(
                ('scheduler_remove_pending_final', identifier),
                lambda ident=identifier: self._remove_pending_final(ident),
            )

    def reconcile_pending(
        self,
        *,
        task_id: str | None = None,
        invocation_id: str | None = None,
        already_locked: bool = False,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[dict]:
        settled: list[dict] = []
        for ident, payload in self._iter_pending_finals(task_id=task_id, invocation_id=invocation_id):
            tid = payload.get('task_id')
            if not tid:
                self._remove_pending_final(ident)
                continue
            with self._coordinator_lock:
                if ident in self._owned_tasks:
                    continue

            def _apply_one():
                def _tx():
                    tx_kwargs = {'label': 'scheduler.reconcile_pending_final'}
                    if timeout_s is not None:
                        tx_kwargs['timeout_s'] = timeout_s
                    with self.store.transaction(**tx_kwargs) as store:
                        loaded = store._repo.load(REQUESTS, ident)
                        if loaded is None:
                            return None
                        current, revision = loaded
                        if not dispatch_needs_settlement(current):
                            return None
                        updated = self._resolve_final_record(
                            store,
                            current,
                            tid,
                            dispatch_state=str(payload.get('dispatch_state') or 'completed'),
                            dispatch_error=payload.get('dispatch_error'),
                            slim_result=payload.get('result'),
                            exit_task_status=payload.get('exit_task_status'),
                            waiting_at_exit=payload.get('waiting_at_exit'),
                        )
                        store._repo.save(REQUESTS, ident, updated, revision)
                        self._register_remove_pending_final_post_commit(store, ident)
                        return updated

                if attempts is not None:
                    return run_settlement_write(_tx, attempts=attempts)
                return run_settlement_write(_tx)

            try:
                if already_locked:
                    updated = _apply_one()
                else:
                    with task_dispatch_lock(self.store, tid):
                        updated = _apply_one()
                self._remove_pending_final(ident)
            except (RuntimeBusy, RepositoryBusy):
                continue
            if updated is not None:
                settled.append(updated)
        return settled

    def enqueue(self, task_id, mode='adaptive', options=None, *, action_id=None):
        task = self.store.load_task(task_id)
        if task is None or task.record.product_id != self.product_id:
            raise ValueError('Task does not belong to this product.')
        self.reconcile_pending(task_id=task_id)
        with self.store.transaction() as store:
            if action_id:
                action = action_for_dispatch(store, action_id, task_id)
                if action.get('dispatch_id'):
                    return store._repo.load(REQUESTS, action['dispatch_id'])[0]
            if reason := execution_block_reason(store, task_id):
                raise ValueError(reason)
            active = self._requests(store, task_id, ACTIVE)
            if active:
                if action_id:
                    acknowledge_dispatch(store, action_id, dispatch_id=active[-1][0])
                return active[-1][1]
            identifier = self.ids.mint('dispatch')
            body = {'invocation_id': identifier, 'task_id': task_id, 'product_id': self.product_id,
                    'mode': mode, 'options': options or {}, 'status': 'queued', 'simulation': True}
            store._repo.save(REQUESTS, identifier, body, 0)
            if action_id:
                acknowledge_dispatch(store, action_id, dispatch_id=identifier)
            store.append_decision(self.ids.mint('op'), {
                'by': 'operator', 'task_id': task_id, 'disposition': 'approved',
                'invocation_id': identifier, 'reason': 'Explicit persistent execution request.',
            })
        return body

    def status(self, task_id):
        return {'requests': [body for _id, body, _rev in self._requests(self.store, task_id)]}

    def cancel(self, task_id):
        with self.store.transaction() as store:
            for identifier, body, revision in self._requests(store, task_id, ACTIVE):
                state = 'cancelled' if body['status'] == 'queued' else 'cancelling'
                store._repo.save(REQUESTS, identifier, {**body, 'status': state}, revision)
        return self.status(task_id)

    def pause(self, task_id):
        with self.store.transaction() as store:
            for identifier, body, revision in self._requests(store, task_id, {'queued', 'running', 'pausing'}):
                state = 'paused' if body['status'] == 'queued' else 'pausing'
                store._repo.save(REQUESTS, identifier, {**body, 'status': state}, revision)
        return self.status(task_id)

    def run_once(self):
        reconciled = self.reconcile_pending()
        queued = sorted(
            self.store._repo.list_collection(REQUESTS, status='queued'),
            key=lambda row: int(row[0].removeprefix('dispatch-')),
        )
        for identifier, request, _revision in queued:
            if request['product_id'] != self.product_id or request['status'] != 'queued':
                continue
            try:
                with task_dispatch_lock(self.store, request['task_id']):
                    result = self._consume(identifier)
            except RuntimeBusy:
                continue
            if result is not None:
                return result
        if reconciled:
            return reconciled[0]
        return None

    def run_invocation(self, identifier):
        request = self.store._repo.load(REQUESTS, identifier)[0]
        if request['product_id'] != self.product_id:
            raise ValueError('Dispatch request belongs to another product.')
        try:
            with task_dispatch_lock(self.store, request['task_id']):
                reconciled = self.reconcile_pending(
                    task_id=request['task_id'], invocation_id=identifier, already_locked=True,
                )
                if reconciled:
                    return reconciled[-1]
                return self._consume(identifier) or self.store._repo.load(REQUESTS, identifier)[0]
        except RuntimeBusy:
            return self.store._repo.load(REQUESTS, identifier)[0]

    def _consume(self, identifier):
        # Ownership publication and shutdown's snapshot share this lock. A queued thread that
        # loses the cross-process task lock never gives this process permission to pause it.
        with self._coordinator_lock:
            if self._stop.is_set():
                return None
            claimed = self._claim(identifier)
            if claimed is None:
                return None
            self._owned_tasks[identifier] = claimed['task_id']
        try:
            return self._execute(identifier, claimed)
        finally:
            with self._coordinator_lock:
                self._owned_tasks.pop(identifier)

    def _claim(self, identifier):
        with self.store.transaction() as store:
            body, revision = store._repo.load(REQUESTS, identifier)
            if body['status'] != 'queued':
                return None
            if reason := execution_block_reason(store, body['task_id']):
                store._repo.save(REQUESTS, identifier, {**body, 'status': 'blocked', 'error': reason, 'settled': True}, revision)
                return None
            # A coordinator may wait while sessions occupy capacity. Session claims, not
            # coordinator threads, own the global/task/provider limits.
            store._repo.save(REQUESTS, identifier, {**body, 'status': 'running', 'settled': False}, revision)
        return body

    def _execute(self, identifier, body):
        try:
            result = self.dispatch(body['task_id'], body['mode'], body['options'])
            state, error = 'completed', None
        except Exception as failure:  # The worker boundary records errors; other tasks can proceed.
            result, state, error = None, 'failed', (str(failure) or type(failure).__name__)

        slim_result = self._slim_dispatch_result(body['task_id'], result)

        def _persist_final():
            with self.store.transaction(label='scheduler.finish_invocation') as store:
                current, revision = store._repo.load(REQUESTS, identifier)
                updated = self._resolve_final_record(
                    store,
                    current,
                    body['task_id'],
                    dispatch_state=state,
                    dispatch_error=error,
                    slim_result=slim_result,
                )
                store._repo.save(REQUESTS, identifier, updated, revision)
                self._register_remove_pending_final_post_commit(store, identifier)
                return updated

        try:
            settled = run_settlement_write(_persist_final)
            self._remove_pending_final(identifier)
            return settled
        except RepositoryBusy as busy_err:
            exit_task_status = None
            waiting_at_exit = None
            try:
                loaded_task = self.store.load_task(body['task_id'])
                if loaded_task is not None:
                    exit_task_status = loaded_task.record.status
                    if exit_task_status != statuses.RUNNING or error is not None:
                        waiting_at_exit = False
                    else:
                        work = self.store.list_work_orders(body['task_id'])
                        waiting_at_exit = any(
                            row.record.status in (statuses.PENDING, statuses.RUNNING, statuses.WAITING)
                            for row in work
                        )
            except Exception:
                pass
            self._write_pending_final(identifier, {
                'invocation_id': identifier,
                'task_id': body['task_id'],
                'product_id': self.product_id,
                'dispatch_state': state,
                'dispatch_error': error,
                'exit_task_status': exit_task_status,
                'waiting_at_exit': waiting_at_exit,
                'result': slim_result,
            })
            return {
                **body,
                'status': 'settlement_pending',
                'settlement_pending': True,
                'dispatch_state': state,
                'dispatch_error': error,
                'result': None,
                'error': error or str(busy_err),
                'waiting': False,
            }

    def reconcile(self, task_id):
        """After confirmed takeover, close old invocations; resumption needs a new enqueue."""
        with task_dispatch_lock(self.store, task_id):
            with self.store.transaction() as store:
                if any(s.record.task_id == task_id for s in store.list_inflight_sessions()):
                    raise RuntimeBusy('Cleanup is still unconfirmed.')
                for identifier, body, revision in self._requests(store, task_id, ACTIVE):
                    store._repo.save(REQUESTS, identifier, {**body, 'status': 'interrupted'}, revision)
            self.clear_pending_finals_for_task(task_id)
        return self.status(task_id)

    def serve(self, stop_event=None, poll_seconds=0.5):
        stop = stop_event or self._stop
        while not stop.is_set():
            self._launch_queued()
            stop.wait(poll_seconds)

    def _launch_queued(self):
        self.reconcile_pending()
        queued = self.store._repo.list_collection(REQUESTS, status='queued')
        for identifier, request, _revision in queued:
            if self._stop.is_set():
                break
            if request['product_id'] != self.product_id or request['status'] != 'queued':
                continue
            with self._coordinator_lock:
                if identifier in self._coordinators:
                    continue
                thread = Thread(target=self._coordinate, args=(identifier, request['task_id']),
                                name=f'plumb-task-{request["task_id"]}', daemon=True)
                self._coordinators[identifier] = thread
                thread.start()

    def _coordinate(self, identifier, task_id):
        try:
            with task_dispatch_lock(self.store, task_id):
                self._consume(identifier)
        except RuntimeBusy:
            pass  # Another process owns this task; the persisted request remains queued.
        finally:
            with self._coordinator_lock:
                self._coordinators.pop(identifier)

    def start(self, workers=None):
        if any(thread.is_alive() for thread in self._threads):
            return
        self._stop.clear()
        # One coordinator per requested task lets a saturated task yield to other tasks.
        # The historical workers argument does not impose a second expert concurrency cap.
        self._threads = [Thread(target=self.serve, name='plumb-scheduler', daemon=True)]
        for thread in self._threads:
            thread.start()

    def shutdown(self, *, wait: bool = True):
        # Do not falsely cancel an active invocation when the poller stops. Its execution retains
        # ownership until it settles, or explicit recovery confirms the process/resource exit.
        self._stop.set()
        if wait:
            for thread in self._threads:
                thread.join()

    def active_task_ids(self):
        with self._coordinator_lock:
            return set(self._owned_tasks.values())

    def join(self):
        with self._coordinator_lock:
            threads = tuple(self._coordinators.values())
        for thread in threads:
            thread.join()

    @staticmethod
    def _requests(store, task_id, states=None):
        rows = [(identifier, body, revision)
                for identifier, body, revision in store._repo.list_collection(REQUESTS, task_id=task_id)
                if body.get('task_id') == task_id and (states is None or body.get('status') in states)]
        return sorted(rows, key=lambda row: int(row[0].removeprefix('dispatch-')))
