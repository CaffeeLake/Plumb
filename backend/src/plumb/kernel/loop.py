"""Model-free dispatch and Delivery settlement with injected clocks, IDs and executors.
The conductor proposes; the kernel binds experts, checks evidence and owns cleanup.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event, Lock, Thread
import time

from plumb.contracts.authorization import Authorization
from plumb.contracts.budget import Budget
from plumb.contracts.delivery import Delivery
from plumb.contracts.executor import SessionResult, UsageRecord
from plumb.contracts.provider_error import is_quota_exhausted
from plumb.contracts.scheduling import SchedulingPolicy, DEFAULT_CAPACITY
from plumb.executor.base import ExecutorError
from plumb.kernel import gates, statuses
from plumb.kernel.agents import prepare_agent, finish_agent, attempt_failures
from plumb.kernel.capability_admission import candidate_admission
from plumb.kernel.dispatcher import CodeFallbackDispatcher
from plumb.kernel.ledger import BudgetLedger
from plumb.kernel.execution import (
    execution_block_reason, finish_stopped_task, spend_round, settle_session_usage,
)
from plumb.kernel.session_workspace import prepare_session_workspace, sync_product_notes
from plumb.kernel.records import Session, Task, WorkOrder
from plumb.kernel.store import Stored
from plumb.kernel.taskpack_builder import build_taskpack, work_profile_entry, work_must_read
from plumb.kernel.assigned_inputs import prepare_inputs, check_assessments, audit_prompt_context
from plumb.kernel.session_prompt import expert_prompt
from plumb.kernel.session_context import prepare_context
from plumb.persistence.session_runtime import SessionRuntime, execution_lock
from plumb.persistence.task_owner import task_owner
from plumb.kernel.expert_policy import expert_policy, bind_exit_gate, bounded_budget
from plumb.kernel.environment_dispatch import dispatch_ready, dispatch_block_reason
from plumb.kernel.scheduling import refresh_dependencies, blocked_delivery_work, waiting_work
from plumb.kernel.admission import clear_lead_demand, record_demand, record_claim
from plumb.kernel.dialogue_admission import input_wait_reason
from plumb.kernel.parallel import ParallelSessions
from plumb.kernel.attempt_execution import (
    FailedSessionWriteBusy, SETTLEMENT_BUSY_DISPOSITION,
    _collect_uncleaned_session_external_ids,
    execute_claimed, archive_completed_session, commit_completed_session, archive_result,
    reconcile_settlement_busy_sessions,
)
from plumb.kernel.product_material_admission import bind_product_material_inputs
from plumb.persistence.source_runtime import RuntimeBusy
from plumb.persistence.write_gate import RepositoryBusy, run_settlement_write
from plumb.kernel.audit_context import prepare_audit_context
from plumb.kernel.delivery_record import append_delivery
from plumb.kernel.delivery_waits import record_wait_request, settle_wait_request
from plumb.kernel.environment_handoff import judge_checkpoint_handoff, settle_checkpoint_handoff
from plumb.kernel.material_handoff import judge_material_handoff, settle_material_handoff
from plumb.kernel.prerequisite_handoff import judge_prerequisite_handoff, settle_terminal_prerequisite
from plumb.kernel.material_admission import bind_prepared_inputs
from plumb.kernel.lab_admission import block_idle_task, hold_node_candidate
from plumb.kernel.work_replacement import replacement_input_work, replacement_profile_entry
from plumb.kernel.provider_cooldown import clear_quota_circuit, record_success
from plumb.kernel.work_dependencies import bind_dependency_inputs
from plumb.kernel.delivery_identity import session_contract, schema_for_session, next_delivery_round
from plumb.kernel.delivery_submission import (
    prepare_submission, submission_outcome, settle_format_work, collect_candidate, judge_final_delivery,
)
from plumb.kernel.format_recovery import claim_format_session, rearm_format_after_cleanup
from plumb.kernel.session_resources import resource_catalog
from plumb.kernel.exit_review import commit_exit_gate, settle_exit_reviews
from plumb.kernel.runtime_failures import (
    record_failure, settle_failed_session, claim_retry, execution_succeeded,
    has_startup_retry,
)

# Session roles (docs/02 §6). P1-a dispatches only experts; the Lead arrives with the conductor.
ROLE_EXPERT = 'expert'
ROLE_LEAD = 'lead'

# Run parameters (docs/02 §7, overridable by contract). Defaults are the pinned values.
DEFAULT_MAX_INFLIGHT = DEFAULT_CAPACITY
DEFAULT_MAX_ATTEMPTS = 3
CANCEL_POLL_INTERVAL_S = 0.25
HEARTBEAT_INTERVAL_S = 60.0
_TRANSIENT_NO_ROLLBACK_ERROR_KINDS = frozenset({
    'provider_rate_limit',
    'provider_quota_exhausted',
    'repository_busy',
})


def build_delivery_contract_reminder(work, session=None) -> str:
    """Concise 4-line deterministic JSON Delivery contract reminder for multi-model protocols."""
    criterion_ids = [
        str(item['id'])
        for item in (getattr(session, 'acceptance_items', None) or ())
        if isinstance(item, dict) and item.get('id')
    ]
    crit_hint = ', '.join(criterion_ids) if criterion_ids else 'exact TaskPack acceptance criteria'
    return (
        '\nDeterministic Delivery contract reminder (responses / chat_completions / anthropic_messages):\n'
        '1. Stage all required OutputSlot files first via staging tools and collect their exact artifact_refs.\n'
        f'2. Return exact work_order_id={work.work_order_id!r} and cover every criterion_id ({crit_hint}).\n'
        '3. Output a single raw JSON object matching the Delivery schema with no Markdown fences or surrounding prose.\n'
    )

@dataclass(frozen=True, slots=True)
class RoundResult:
    """What one ``run_round`` did — the handle an integration test asserts against."""

    reaped: tuple[str, ...] = field(default_factory=tuple)
    dispatched: tuple[str, ...] = field(default_factory=tuple)
    dispositions: dict = field(default_factory=dict)
    budget_exhausted: bool = False
    ledger: dict = field(default_factory=dict)
    completed: tuple[str, ...] = field(default_factory=tuple)
    waiting: bool = False
    scheduling_wait: bool = False


class KernelLoop:
    """The deterministic scheduling loop. Model-free by construction (docs/02 §3 P1-a)."""

    def __init__(
        self,
        *,
        store,
        executor,
        lease_manager,
        evidence_store,
        clock,
        ids,
        mount,
        product_id,
        max_inflight: int = DEFAULT_MAX_INFLIGHT,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        metering_store=None,
        experiment_executor=None,
        host_tools=None,
        scheduling=None,
    ):
        self._store = store
        self._executor = executor
        self._lease = lease_manager
        if self._lease is not None:
            if hasattr(self._lease, '_metering'):
                self._lease._metering = metering_store is not None
            if hasattr(self._lease, '_ids'):
                self._lease._ids = ids
        self._evidence = evidence_store
        if self._evidence is not None and callable(getattr(self._evidence, 'bind_repository', None)):
            repo_obj = getattr(store, '_repo', None)
            if repo_obj is not None:
                self._evidence.bind_repository(repo_obj)
        self._clock = clock
        self._ids = ids
        self._mount = mount
        self._product_id = product_id
        self._parallel = ParallelSessions(max_inflight)
        self.scheduling = scheduling or SchedulingPolicy(max_inflight, max_inflight)
        self._max_attempts = max_attempts
        # Optional honest usage ledger (docs/03 §1). None → no metering, P1 behavior unchanged.
        self._metering = metering_store
        self._experiment_executor = experiment_executor
        self._host_tools = host_tools
        self._mount_lock = Lock()
        self._mounted_report = None
        self._lead_wakes = {}
        self._cancel_lock = Lock()
        self._cancel_cache = {}

    @property
    def scheduling(self) -> SchedulingPolicy:
        return self._scheduling

    @scheduling.setter
    def scheduling(self, policy: SchedulingPolicy) -> None:
        import os
        from plumb.persistence.provider_cooldown import _read_workspace_configured_provider

        self._scheduling = policy
        self._max_inflight = policy.max_inflight
        repo = getattr(self._store, '_repo', None)
        self._scheduling_ws_baseline = _read_workspace_configured_provider(repo) if repo is not None else None
        self._scheduling_env_baseline = (os.environ.get('PLUMB_CODEX_PROVIDER') or '').strip()

    def effective_provider_id(self, task_id: str | None = None) -> str:
        return self.effective_scheduling_policy(task_id).provider_id

    def effective_scheduling_policy(self, task_id: str | None = None) -> SchedulingPolicy:
        from plumb.persistence.provider_cooldown import resolve_task_provider_id, workspace_provider_settings

        workspace_pid, limits = workspace_provider_settings(getattr(self._store, '_repo', None))
        base_pid = self._scheduling.provider_id or 'default'
        provider_id = resolve_task_provider_id(
            self._store,
            task_id,
            default_provider_id=base_pid,
            configured_provider_id=base_pid,
            workspace_provider_id=workspace_pid,
            baseline_workspace_provider_id=self._scheduling_ws_baseline,
            baseline_env_provider_id=self._scheduling_env_baseline,
        )
        current = self._scheduling.provider_max_inflight
        # The built-in default has no provider cap unless explicitly configured.
        # Preserve the existing cap for unknown provider names.
        limit = limits.get(provider_id, None if provider_id == 'default' else current)
        if provider_id == base_pid and (limit is None or (current is not None and current <= limit)):
            return self._scheduling
        return replace(self._scheduling, provider_id=provider_id, provider_max_inflight=limit)

    def start_task(self, authorization: Authorization, goal: str, *, research_reform=False) -> Task:
        """Run the authorization start-gate, persist the task, seed its budget ledger.

        The gate is the line that can't be sanded (docs/06 §7.4): no contract → no start. A started
        task gets an empty usage ledger; historical cap arguments do not restrict execution.
        """
        gates.authorize_start(authorization)
        if begin_task := getattr(self._mount, 'begin_task', None):
            begin_task(product_id=self._product_id, task_id=authorization.task_id)
        task = Task(
            task_id=authorization.task_id,
            product_id=self._product_id,
            goal=goal,
            scope=authorization.scope,
            mode=authorization.mode,
            status=statuses.RUNNING,
            budget=authorization.budget,
            read_roots=authorization.read_roots,
            goal_criteria=authorization.goal_criteria,
            lab_observation=authorization.lab_observation,
        )
        ledger = BudgetLedger.from_budget(authorization.budget)
        with self._store.transaction() as store:
            store.create_task(task)
            store.save_budget(task.task_id, ledger.as_dict(), 0)
            clear_quota_circuit(store, self.effective_provider_id(task.task_id))
            if research_reform:
                from plumb.kernel.research_contract import bind

                bind(store, task, self._clock.now())
        return task

    def run_round(self, task_id: str, *, prepare_environment: bool = True, admission_guard=None) -> RoundResult:
        try:
            with task_owner(self._store, task_id), execution_lock(
                    self._store.sessions_root / '.rounds' / f'{task_id}.lock'), candidate_admission(
                        self, task_id, admission_guard) as guard:
                return self._run_parallel_round(task_id, prepare_environment=prepare_environment,
                                                admission_guard=guard)
        except (RuntimeBusy, RepositoryBusy):
            # Scheduling or writer admission is busy. Durable results remain available
            # to the next pass; this return carries no completion batch.
            return self._round_result(task_id, waiting=True, scheduling_wait=True)

    def reconcile_inflight(self, task_id: str) -> tuple[str, ...]:
        reconciled = list(reconcile_settlement_busy_sessions(self, task_id=task_id))
        reaped = tuple(self._lease.reap(task_id=task_id))
        if reaped:
            self._requeue_reaped(reaped)
            reconciled.extend(sid for sid in reaped if sid not in reconciled)
        return tuple(reconciled)

    def _consume_parallel_completed(self, task_id: str, reaped_out: list[str] | None = None) -> list:
        raw = list(self._parallel.take_completed(task_id))
        if any(getattr(item, 'disposition', None) == SETTLEMENT_BUSY_DISPOSITION for item in raw):
            settled = [
                item for item in raw
                if getattr(item, 'disposition', None) != SETTLEMENT_BUSY_DISPOSITION
            ]
            try:
                extra = self.reconcile_inflight(task_id)
            except (RuntimeBusy, RepositoryBusy):
                extra = ()
            if reaped_out is not None:
                reaped_out.extend(sid for sid in extra if sid not in reaped_out)
            return settled
        return raw

    def _run_parallel_round(self, task_id, *, prepare_environment=True, admission_guard=None):
        reaped = list(self.reconcile_inflight(task_id))
        if execution_block_reason(self._store, task_id):
            self.drain_active(task_id)
            reaped.extend(sid for sid in self.reconcile_inflight(task_id) if sid not in reaped)
            with self._store.transaction() as store:
                clear_lead_demand(store, task_id)
                finish_stopped_task(store, task_id)
            return self._round_result(task_id, tuple(reaped))
        from plumb.kernel.orchestration_ports import get_orchestration_ports

        if prepare_environment:
            get_orchestration_ports().ensure_preparation(self._store, self._ids, task_id)
        from plumb.kernel.port_publication import (
            defer_port_disk_exports,
            reconcile_deferred_port_publications,
        )

        with defer_port_disk_exports(self._store, self._evidence, self._ids):
            settle_exit_reviews(self._store, self._ids, task_id, max_attempts=self._max_attempts, evidence=self._evidence)
        reconcile_deferred_port_publications(self._store, self._evidence, self._ids, task_id=task_id)
        self.advance_research(task_id)
        report = self.mount_report(task_id)
        dispatcher = CodeFallbackDispatcher(report)
        from plumb.kernel.admission import demand_write_needed

        now = self._clock.now()
        eff_provider_id = self.effective_provider_id(task_id)
        if demand_write_needed(self._store, task_id, eff_provider_id, now):
            with self._store.transaction() as store:
                record_demand(store, task_id, eff_provider_id, now)

        staged_completions: list = []
        dispatched: list[str] = []
        had_write_busy = False
        try:
            staged_completions.extend(self._consume_parallel_completed(task_id, reaped_out=reaped))
            self._raise_completion_errors(task_id, staged_completions)
            try:
                self._fill_slots(
                    task_id, report, dispatcher,
                    admission_guard=admission_guard, dispatched_out=dispatched,
                )
            except (RuntimeBusy, RepositoryBusy):
                if not staged_completions and not dispatched and not reaped:
                    raise
                had_write_busy = True

            if not staged_completions and not had_write_busy and self._parallel.has_owned(task_id):
                self.wait_for_activity(task_id)
                staged_completions.extend(self._consume_parallel_completed(task_id, reaped_out=reaped))
                self._raise_completion_errors(task_id, staged_completions)
                if staged_completions:
                    try:
                        self._fill_slots(
                            task_id, report, dispatcher, dispatched,
                            admission_guard=admission_guard, dispatched_out=dispatched,
                        )
                    except (RuntimeBusy, RepositoryBusy):
                        had_write_busy = True
            elif staged_completions and not had_write_busy and not dispatched:
                # Note: initial _fill_slots above already ran after first consume; only refill on post-wait completions.
                pass

            if not had_write_busy:
                try:
                    refresh_dependencies(self._store, task_id)
                except (RuntimeBusy, RepositoryBusy):
                    if not staged_completions and not dispatched and not reaped:
                        raise
                    had_write_busy = True

            pending_orders = self._store.list_pending_work_orders(task_id)
            has_active = self.has_active(task_id)
            waiting = True if had_write_busy else (has_active or bool(pending_orders))
            has_cleanup_hold = any(row.record.waiting_for == 'lab_cleanup' for row in pending_orders)
            end_now = self._clock.now()
            end_provider_id = self.effective_provider_id(task_id)
            if not had_write_busy and (
                demand_write_needed(self._store, task_id, end_provider_id, end_now, waiting=waiting)
                or not waiting
                or (has_cleanup_hold and not has_active)
            ):
                try:
                    with self._store.transaction() as store:
                        record_demand(store, task_id, end_provider_id, end_now, waiting=waiting)
                        block_idle_task(store, self._ids, task_id, evidence=self._evidence)
                except (RuntimeBusy, RepositoryBusy):
                    if not staged_completions and not dispatched and not reaped:
                        raise
                    had_write_busy = True
                    waiting = True

            round_out = self._round_result(
                task_id,
                tuple(reaped),
                dispatched,
                {item.work_order_id: item.disposition for item in staged_completions},
                completed=tuple(item.work_order_id for item in staged_completions),
                waiting=waiting,
                scheduling_wait=had_write_busy,
            )
            staged_completions.clear()
            return round_out
        except (RuntimeBusy, RepositoryBusy):
            if staged_completions:
                self._parallel.restore_completed(task_id, staged_completions)
            raise

    def _raise_completion_errors(self, task_id, completed):
        from plumb.kernel.attempt_execution import CoordinatorCircuitBreakerError

        failing = [item for item in completed if item.error]
        if failing:
            first = failing[0]
            source = ('coordinator_error'
                      if isinstance(first.error, CoordinatorCircuitBreakerError)
                      else 'session_exception')
            error_type = getattr(first.error, 'original_type', None) or type(first.error).__name__
            self.interrupt_task(
                task_id,
                source=source,
                error_type=error_type,
                reason=str(first.error),
                session_id=first.session_id,
                failure_id=first.session_id,
            )
            if isinstance(completed, list):
                remaining = [item for item in completed if item is not first]
                completed.clear()
                if remaining:
                    self._parallel.restore_completed(task_id, remaining)
            try:
                self.drain_active(task_id)
            except Exception:
                # Preserve the primary triggering exception rather than masking it with drain noise.
                pass
            raise first.error

    def advance_research(self, task_id):
        from plumb.kernel.environment_repair import advance_repairs
        from plumb.kernel.host_waits import pending_host_waits, reconcile_host_waits
        from plumb.kernel.orchestration_ports import get_orchestration_ports

        ports = get_orchestration_ports()
        if ports.active_holds(self._store) or pending_host_waits(self._store, task_id):
            with self._store.transaction() as store:
                ports.reconcile_holds(store, self._ids, task_id)
                reconcile_host_waits(store, self._ids, task_id)
        return advance_repairs(self._store, self._ids, self._evidence, task_id)

    def _fill_slots(self, task_id, report, dispatcher, already=(), *, admission_guard=None,
                    dispatched_out: list[str] | None = None):
        dispatched = dispatched_out if dispatched_out is not None else []
        already_set = set(already) | set(dispatched)
        refresh_dependencies(self._store, task_id)
        for work_order in self._store.list_pending_work_orders(task_id):
            if execution_block_reason(self._store, task_id):
                break
            if work_order.record.work_order_id in already_set:
                continue
            if self._dispatch(work_order, report, dispatcher, task_id, admission_guard=admission_guard):
                dispatched.append(work_order.record.work_order_id)
                already_set.add(work_order.record.work_order_id)
        return dispatched

    def _round_result(self, task_id, reaped=(), dispatched=(), dispositions=None, *, completed=(),
                      waiting=False, scheduling_wait=False):
        task = self._store.load_task(task_id).record
        ledger = BudgetLedger.from_dict(self._store.load_budget(task_id)[0], task.budget)
        return RoundResult(
            reaped=tuple(reaped), dispatched=tuple(dispatched),
            dispositions=dispositions or {}, budget_exhausted=ledger.exhausted,
            ledger=ledger.as_dict(),
            completed=completed, waiting=waiting, scheduling_wait=scheduling_wait,
        )

    # ---- dispatch one work order ------------------------------------------
    def _dispatch(self, work_order, report, dispatcher, task_id, *, admission_guard=None):
        expert_id = dispatcher.select_expert(work_order.record)
        role = self._work_role(work_order.record)
        if self.session_admission_reason(self._store, task_id,
                                         work=work_order.record.with_expert(expert_id), role=role):
            return None
        entry = replacement_profile_entry(
            self._store, work_order.record, work_profile_entry(report, work_order.record.with_expert(expert_id)))
        policy = expert_policy(entry)
        try:
            with self._store.transaction(cancelled=lambda: execution_block_reason(self._store, task_id)) as store:
                fresh = store.load_work_order(work_order.record.work_order_id)
                chosen = fresh.record.with_expert(expert_id)
                if admission_guard is not None and not admission_guard(store, chosen):
                    return None
                if fresh.record.status != statuses.PENDING or not dispatch_ready(store, fresh.record):
                    return None
                had_lab_cleanup_wait = fresh.record.waiting_for == 'lab_cleanup'
                if hold_node_candidate(store, self._ids, fresh):
                    return None
                if had_lab_cleanup_wait:
                    fresh = store.load_work_order(work_order.record.work_order_id)
                    chosen = fresh.record.with_expert(expert_id)
                if self.session_admission_reason(store, task_id, work=chosen, role=role):
                    return None
                from plumb.kernel.format_recovery import local_format_continuation_pending
                from plumb.kernel.wait_classification import classification_dispatch_allowed

                if classification_dispatch_allowed(store, chosen) or local_format_continuation_pending(store, chosen):
                    bound = chosen  # A tool-free source reply keeps its exact frozen research contract.
                else:
                        bound = bind_prepared_inputs(store, bind_dependency_inputs(
                            store, bind_exit_gate(chosen, policy, store=store,
                                                  evidence=self._evidence)))
                        bound = bind_product_material_inputs(store, self._evidence, self._ids, Stored(bound, fresh.revision))
                if bound is None:
                    return None
                running = replace(bound.with_expert(expert_id).with_status(statuses.RUNNING).with_attempt(),
                                  waiting_for='', wait_reason='', wait_generation=None)
                work_order = store.save_work_order(Stored(running, fresh.revision))
                session = self._open_session(work_order.record, task_id, store=store)
                from plumb.kernel.impact_basis import record_claim_basis
                from plumb.kernel.session_material_inputs import freeze_session_material_inputs

                freeze_session_material_inputs(store, self._ids, work_order.record, session.record)
                record_claim_basis(store, self._ids, fresh.record, work_order.record, session.record)
        except InterruptedError:
            return None
        self._parallel.submit(task_id, session.record.session_id, work_order.record.work_order_id,
                              lambda: self._execute_claimed(work_order, report, task_id, session, policy))
        return session.record.session_id

    def _execute_claimed(self, work_order, report, task_id, session, policy):
        return execute_claimed(self, work_order, report, task_id, session, policy)

    def _execute_locked(self, work_order, report, task_id, session, policy):
        with self.session_guard(work_order.record, session.record) as lock_fd:
            # A recovery may have completed before this process acquired the resource lock.
            if self._store.load_session(session.record.session_id).record.status != statuses.SESSION_RUNNING:
                return None
            if self._host_tools and not session.record.repair_of_session_id and not self._host_tools.recheck_environment(
                    work_order.record, session=session.record,
                    cancelled=lambda: self._session_cancelled(task_id, session.record.session_id)):
                return self._defer_session(work_order.record, session.record)
            return self._run_dispatched(work_order, report, task_id, session, lock_fd, policy)

    def _start_session_heartbeat(self, session_id: str | None, stop_event: Event):
        if not session_id:
            return None
        lease = getattr(self, '_lease', None)
        store = getattr(self, '_store', None)
        if lease is None or store is None or not callable(getattr(lease, 'heartbeat', None)):
            return None
        if not callable(getattr(store, 'transaction', None)):
            return None

        def _beat():
            while not stop_event.wait(HEARTBEAT_INTERVAL_S):
                if stop_event.is_set():
                    return
                try:
                    with store.transaction(cancelled=stop_event.is_set, timeout_s=5.0) as tx:
                        current = tx.load_session(session_id)
                        if current is None or current.record.status != statuses.SESSION_RUNNING:
                            return
                        try:
                            lease.heartbeat(current, store=tx)
                        except TypeError:
                            lease.heartbeat(current)
                except Exception:
                    if stop_event.is_set():
                        return

        thread = Thread(target=_beat, name=f'plumb-heartbeat-{session_id}', daemon=True)
        thread.start()
        return thread

    def _defer_session(self, work, session):
        # A readiness probe can lose its prerequisite while queued. No model was started;
        # retain this attempt's identity without charging it against delivery rework.
        usage = UsageRecord(input_tokens=0, cached_input_tokens=0, output_tokens=0,
                            cost_usd=0.0, complete=True)
        result = SessionResult(work.task_id, None, usage)
        SessionRuntime(self._evidence, work.task_id, session.session_id).append({
            'phase': 'result', 'stop_reason': 'dependency_wait', 'cleanup_confirmed': True,
            'usage': usage.as_dict(), 'elapsed_s': 0.0})
        with self._store.transaction() as store:
            current = store.load_session(session.session_id)
            store.save_session(Stored(current.record.with_status(statuses.SESSION_FINISHED).released(),
                                      current.revision))
            finish_agent(store, session.session_id)
            fresh = store.load_work_order(work.work_order_id)
            reason = dispatch_block_reason(store, work) or '等待环境重新通过实际就绪检查。'
            updated = waiting_work(store, fresh.record, reason)
            task = store.load_task(work.task_id).record
            if task.status in (statuses.PAUSING, statuses.PAUSED):
                updated = updated.with_status(statuses.PAUSED)
            elif task.status != statuses.RUNNING:
                updated = updated.with_status(statuses.CANCELLED)
            store.save_work_order(Stored(updated, fresh.revision))
            store.append_event(self._ids.mint('evt'), {
                'kind': 'session_deferred', 'task_id': work.task_id, 'session_id': session.session_id,
                'work_order_id': work.work_order_id, 'attempt': work.attempts, 'reason': reason})
            settle_session_usage(store, session.session_id, work.task_id, result, 0.0,
                                 unstarted=True, metering=self._metering is not None, debit_round=False)
            finish_stopped_task(store, work.task_id)
        return 'waiting'

    def _run_dispatched(self, work_order, report, task_id, session, lock_fd, policy):
        from plumb.contracts.io_registry import EXPERT_IO_REGISTRY
        from plumb.kernel.port_mounter import mount_port_inputs
        from plumb.kernel.material_input_contract import uses_port_inputs
        from plumb.kernel.session_material_inputs import session_material_inputs

        expert_id = work_order.record.expert_id
        entry = replacement_profile_entry(self._store, work_order.record, work_profile_entry(report, work_order.record))
        with self.preparing_session(task_id, session.record.session_id):
            directory = self.prepare_session(entry, task_id, session.record.session_id)
            executor = self._work_executor(work_order.record)
            input_work = replacement_input_work(self._store, work_order.record)
            input_descriptors = prepare_inputs(input_work, self._evidence, directory, store=self._store)
            if (expert_id in EXPERT_IO_REGISTRY
                    and not input_work.exit_review_for
                    and not session.record.repair_of_session_id
                    and uses_port_inputs(self._store, input_work)):
                bound_slots = session_material_inputs(self._store, input_work, session.record)
                mount_port_inputs(
                    self._store, self._evidence, task_id, expert_id, directory, bound_slots,
                    port_bindings=input_work.port_bindings,
                )
            context = prepare_context(input_work, self._store, self._evidence, directory)
            context += audit_prompt_context(input_work, self._evidence)
            context += build_delivery_contract_reminder(input_work, session.record)
            audit = prepare_audit_context(input_work, self._store, directory, evidence=self._evidence)
            task = self._store.load_task(task_id).record
            taskpack = build_taskpack(
                report, work_order=input_work, budget=bounded_budget(self._pack_budget(task_id), policy),
                scope=task.scope, mode=task.mode, store=self._store,
                lab_observation=task.lab_observation, input_descriptors=input_descriptors,
                session=session.record, resources=resource_catalog(directory, work_must_read(entry, input_work)),
                audit=audit, expert_entry=entry, evidence=self._evidence,
            )
            taskpack_path = taskpack.write(directory)
            request = self.session_request(
                task_id, session.record.session_id, directory, taskpack_path,
                # Identity and acceptance are kernel facts; the model must not have to guess them.
                prompt=expert_prompt(taskpack_path.read_text(encoding='utf-8'),
                                     input_work, self._store, context=context),
                output_schema=schema_for_session(work_order.record, session.record, store=self._store),
                targets=work_order.record.targets,
                role=session.record.role,
                resource_lock_fd=lock_fd,
                limits=policy['budget'],
            )
        result, elapsed = self.execute_session(request, session.record.session_id, executor=executor)
        disposition = commit_completed_session(
            self, work_order, session, result, elapsed, request=request,
        )
        if not execution_block_reason(self._store, task_id):
            try:
                sync_product_notes(entry, directory)
            except OSError:
                pass
        return disposition

    @contextmanager
    def session_guard(self, work_order, session):
        with SessionRuntime(self._evidence, session.task_id, session.session_id).lock() as descriptor:
            stop_heartbeat = Event()
            heartbeat_thread = self._start_session_heartbeat(
                getattr(session, 'session_id', None), stop_heartbeat,
            )
            try:
                yield descriptor
            finally:
                stop_heartbeat.set()
                if heartbeat_thread is not None:
                    heartbeat_thread.join(timeout=1.0)

    def _work_executor(self, work_order):
        if work_order.operation in ('read', 'research'):
            from plumb.contracts.host_tools import grant_for
            from plumb.kernel.review_scope import assigned_evidence_review

            grant = grant_for(self._store, work_order.task_id) if self._host_tools else None
            if (grant and (grant.get('node') or grant.get('services'))
                    and not assigned_evidence_review(self._store, work_order)
                    and not getattr(self._executor, 'supports_host_tools', False)):
                raise ValueError('This executor does not support the authorized host research tools.')
            return self._executor
        if work_order.operation != 'execute_fixture' or self._experiment_executor is None:
            raise ValueError('No executor for this authorized operation.')
        return self._experiment_executor

    def _commit_delivery(self, work_order, session, result, elapsed):
        task_id = session.record.task_id
        raw_output = result.output
        result, diagnostics, content_problem = prepare_submission(
            self._evidence, work_order.record, session.record, result, store=self._store)
        artifacts, artifact_problem, static_checks = (), None, None
        if not result.stop_reason and not diagnostics and not content_problem and not execution_block_reason(self._store, task_id):
            directory = self._store.sessions_root / self._product_id / task_id / session.record.session_id
            artifacts, artifact_problem = collect_candidate(self._store, self._evidence, directory,
                work_order.record, session.record, result)
            # Heavy CSV/JSON/baseline parsing and exported expert checkers run on the
            # immutable artifact snapshot before entering the settlement write lock.
            if artifact_problem is None:
                from plumb.kernel.delivery_machine_checks import machine_gate_checks
                static_checks = machine_gate_checks(work_order.record, artifacts, self._evidence, task_id,
                    produced_evidence=tuple(row['evidence_id'] for row in result.output.get('evidence_produced', ())))
        # Stop and acceptance serialize on the same database write lock. A stop acknowledged
        # before this transaction prevents both evidence harvesting and successful state changes.
        # Heavy disk exports (vuln registry CSV / 0day fsync) run right after the commit.
        from plumb.kernel.port_publication import clear_active_deferred_exports, defer_port_disk_exports

        def _commit_primary_once():
            with self._store.transaction(label='kernel.commit_delivery') as store:
                current = store.load_session(session.record.session_id).record
                fresh = store.load_work_order(work_order.record.work_order_id).record
                stale = current.status != statuses.SESSION_RUNNING or fresh.attempts != work_order.record.attempts
                charged, reason = settle_session_usage(
                    store, session.record.session_id, task_id, result, elapsed,
                    metering=self._metering is not None, debit_round=False,
                )
                stale = stale or not charged
                blocked = execution_block_reason(store, task_id) or reason or result.stop_reason
                if not stale and not result.stop_reason:
                    execution_succeeded(store, current)
                    if (
                        not blocked
                        and current.role not in ('experiment', 'deployment')
                        and not is_quota_exhausted(result.output_error or '')
                        and (result.output is not None or bool((result.final_text or '').strip()))
                    ):
                        clear_quota_circuit(store, current.provider_id)
                settled_artifacts = () if (stale or blocked) else artifacts
                if stale or blocked:
                    outcome_local = gates.GateOutcome(gates.BLOCKED, blocked or 'Stale session result.')
                else:
                    outcome_local = submission_outcome(
                        store, self._evidence, work_order.record, session.record,
                        result, diagnostics, content_problem, settled_artifacts, artifact_problem,
                        lambda: self._judge(
                            result, work_order.record, task_id, store, artifacts=settled_artifacts,
                            static_checks=static_checks, session_id=session.record.session_id,
                        ),
                        raw_output=raw_output,
                    )
                if charged:
                    spend_round(store, task_id)
                if not stale and not blocked and not result.stop_reason and outcome_local.disposition == gates.ACCEPTED:
                    record_success(store, current, self._clock.now())
                self._record(
                    store, work_order, session, outcome_local, result,
                    stale=stale, artifacts=settled_artifacts, raw_output=raw_output,
                )
                self._settle_research_reviews(store, task_id)
                finish_stopped_task(store, task_id)
                return outcome_local

        with defer_port_disk_exports(self._store, self._evidence, self._ids):
            outcome = run_settlement_write(_commit_primary_once, on_retry=clear_active_deferred_exports)
        from plumb.persistence.agent_runtime_gc import (
            prune_settled_work_order_runtime,
            prune_task_runtimes_on_settle,
        )

        prune_settled_work_order_runtime(
            self._store, self._evidence, task_id, work_order.record.work_order_id,
            session_id=session.record.session_id,
        )
        prune_task_runtimes_on_settle(self._store, self._evidence, task_id)
        return outcome

    def _settle_research_reviews(self, store, task_id):
        from plumb.kernel.environment_repair import settle_repair_routes
        from plumb.kernel.host_waits import reconcile_host_waits
        from plumb.kernel.orchestration_ports import get_orchestration_ports

        settle_exit_reviews(store, self._ids, task_id, max_attempts=self._max_attempts, evidence=self._evidence)
        settle_repair_routes(store, self._ids, self._evidence, task_id)
        get_orchestration_ports().release_finished_holds(store, self._ids, task_id)
        reconcile_host_waits(store, self._ids, task_id)

    def _judge(self, result, work_order, task_id, store, *, artifacts=(), static_checks=None,
               session_id=None) -> gates.GateOutcome:
        from plumb.kernel.orchestration_ports import get_orchestration_ports

        if result.output_error:
            return gates.GateOutcome(gates.BLOCKED, result.output_error)
        if result.output is None:
            return gates.GateOutcome(gates.BLOCKED, 'Session produced no structured output.')
        try:
            delivery = Delivery.from_dict(result.output)
        except (KeyError, TypeError, ValueError) as exc:
            return gates.GateOutcome(gates.BLOCKED, f'Invalid delivery schema: {exc}')
        from plumb.kernel.repair_results import repair_delivery_problem

        if problem := repair_delivery_problem(store, work_order, delivery, self._evidence,
                                              session_id=session_id):
            return gates.GateOutcome(gates.BLOCKED, problem)
        if not (delivery.external_input_requests or delivery.host_control_waits
                or delivery.runtime_prerequisite_gaps):
            if handoff := judge_material_handoff(store, work_order, delivery, self._evidence):
                return handoff
            if handoff := judge_prerequisite_handoff(store, work_order, delivery, self._evidence):
                return handoff
            if handoff := judge_checkpoint_handoff(store, work_order, delivery, self._evidence):
                return handoff
        if reason := check_assessments(result.output, work_order, self._evidence):
            return gates.GateOutcome(gates.BLOCKED, reason)
        if reason := get_orchestration_ports().delivery_problem(store, work_order):
            return gates.GateOutcome(gates.BLOCKED, reason)
        return judge_final_delivery(store, self._evidence, work_order, session_id, delivery,
                                    artifacts=artifacts, static_checks=static_checks)

    def _record(self, store, work_order, session, outcome, result, *, stale, artifacts=(), raw_output=None):
        delivery_id = self._ids.mint('del')
        paused = store.load_task(session.record.task_id).record.status in (statuses.PAUSING, statuses.PAUSED)
        interrupted = bool(result.stop_reason or execution_block_reason(store, session.record.task_id))
        if interrupted:
            receipt = SessionRuntime(self._evidence, session.record.task_id, session.record.session_id).cleanup_receipt()
            rearm_format_after_cleanup(store, session.record, cleanup_confirmed=receipt['cleanup_confirmed'],
                                       evidence=self._evidence)
        append_delivery(store, self._evidence, delivery_id, work_order.record, session.record,
                        outcome, result, artifacts=artifacts, raw_output=raw_output,
                        paused=paused, interrupted=interrupted)
        settled_dynamic = (
            not stale
            and not interrupted
            and not outcome.format_state
            and outcome.disposition == gates.ACCEPTED
            and self._has_dynamic_verification_artifact(artifacts)
        )
        pending_dynamic_review = (
            not stale
            and not interrupted
            and not outcome.format_state
            and outcome.disposition == gates.REVIEW_REQUIRED
        )
        waiting_dynamic = (
            not stale
            and not paused
            and not interrupted
            and not outcome.format_state
            and bool(
                outcome.runtime_prerequisite_gaps
                or outcome.external_input_requests
                or outcome.host_control_waits
            )
        )
        if (work_order.record.expert_id == 'dynamic_prober'
                and not stale
                and not settled_dynamic
                and not pending_dynamic_review
                and not waiting_dynamic
                and outcome.format_state != 'pending'):
            rollback_reason = (
                result.stop_reason
                or outcome.reason
                or f'dynamic_prober settled with disposition={outcome.disposition}'
            )
            self._rollback_dynamic_prober_verifying(store, work_order.record, reason=rollback_reason)
        store.append_decision(self._ids.mint('dec'), {
            'by': 'kernel', 'task_id': session.record.task_id,
            'work_order_id': work_order.record.work_order_id,
            'disposition': outcome.disposition, 'reason': outcome.reason,
        })
        current = store.load_session(session.record.session_id)
        finished = (outcome.audit_complete or outcome.deferred
                    or outcome.disposition in (gates.ACCEPTED, gates.REVIEW_REQUIRED))
        status = statuses.SESSION_FINISHED if finished else statuses.SESSION_BLOCKED
        if current.record.status == statuses.SESSION_RUNNING:
            store.save_session(Stored(current.record.with_status(status).released(), current.revision))
            finish_agent(store, session.record.session_id)
        handled = (not stale and not outcome.format_state and commit_exit_gate(store, self._ids, work_order.record,
                    session.record.session_id, delivery_id, result.output, artifacts, outcome))
        if not stale and not interrupted:
            record_wait_request(store, self._ids, work_order.record, session.record.session_id,
                                delivery_id, outcome)
        if not stale and not handled:
            self._settle_work_order(store, work_order, outcome, result.output, session.record.session_id)
        if (not stale and not interrupted and not outcome.format_state
                and outcome.disposition in (gates.ACCEPTED, gates.REVIEW_REQUIRED)):
            from plumb.kernel.port_publication import publish_delivery_ports_and_ledger

            publish_delivery_ports_and_ledger(
                store, self._evidence, self._ids, work_order.record,
                session.record.session_id, delivery_id, artifacts,
                provisional=(outcome.disposition == gates.REVIEW_REQUIRED),
            )

    def _settle_work_order(self, store, work_order, outcome, output, session_id) -> None:
        self._settle_work_order_state(store, work_order, outcome, output, session_id)
        settled = store.load_work_order(work_order.record.work_order_id)
        if settled is not None:
            from plumb.kernel.material_input_state import reconcile_on_static_producer_exit

            reconcile_on_static_producer_exit(
                store, self._evidence, self._ids, settled.record,
                reason=f'Static producer {settled.record.work_order_id} settled to {settled.record.status}.',
            )

    def _settle_work_order_state(self, store, work_order, outcome, output, session_id) -> None:
        fresh = store.load_work_order(work_order.record.work_order_id)
        task = store.load_task(fresh.record.task_id).record
        rollback_needed = False
        if task.status in (statuses.CANCELLING, statuses.CANCELLED):
            status = statuses.CANCELLED
            rollback_needed = True
        elif task.status in (statuses.PAUSING, statuses.PAUSED):
            status = statuses.PAUSED
            rollback_needed = True
        elif outcome.format_state:
            settle_format_work(store, fresh, outcome)
            if outcome.format_state != 'pending':
                self._rollback_dynamic_prober_verifying(
                    store, fresh.record, reason=outcome.reason or f'format_state={outcome.format_state}',
                )
            return
        elif outcome.runtime_prerequisite_gaps or outcome.external_input_requests or outcome.host_control_waits:
            # Non-terminal WAITING dynamic_prober orders retain ownership of their VERIFYING
            # ledger entries so streaming auto-dispatch cannot clone and settle the same keys
            # behind the waiting order's back.
            settle_wait_request(store, fresh, outcome)
            return
        elif outcome.prerequisite_terminal:
            settle_terminal_prerequisite(store, fresh, outcome)
            self._rollback_dynamic_prober_verifying(
                store, fresh.record, reason=outcome.reason or 'dynamic_prober prerequisite terminal',
            )
            return
        elif outcome.deferred:
            if outcome.material_dependencies:
                settle_material_handoff(store, self._ids, fresh.record, session_id, outcome)
            else:
                settle_checkpoint_handoff(store, self._ids, fresh.record, session_id, outcome.reason)
            self._rollback_dynamic_prober_verifying(
                store, fresh.record, reason=outcome.reason or 'dynamic_prober deferred',
            )
            return
        elif outcome.disposition == gates.ACCEPTED or outcome.audit_complete:
            status = statuses.COMPLETED
        elif attempt_failures(store, fresh.record) >= self._max_attempts:
            status = statuses.BLOCKED
            rollback_needed = True
        elif blocked := blocked_delivery_work(store, fresh.record, outcome, output):
            store.save_work_order(Stored(blocked, fresh.revision))
            self._rollback_dynamic_prober_verifying(
                store, blocked, reason=blocked.wait_reason or outcome.reason or 'dynamic_prober blocked',
            )
            return
        else:
            status = statuses.PENDING
            rollback_needed = outcome.disposition != gates.ACCEPTED
        store.save_work_order(Stored(fresh.record.with_status(status), fresh.revision))
        if rollback_needed:
            self._rollback_dynamic_prober_verifying(
                store, fresh.record, reason=outcome.reason or f'dynamic_prober settled to {status}',
            )

    def session_admission_reason(self, store, task_id, *, role='expert', work=None) -> str | None:
        problem = self.session_admission_problem(store, task_id, role=role, work=work)
        return problem.reason if problem else None

    def session_admission_problem(self, store, task_id, *, role='expert', work=None):
        from plumb.kernel.session_admission import admission_problem

        return admission_problem(self, store, task_id, role=role, work=work)

    @contextmanager
    def preparing_session(self, task_id, session_id):
        import sqlite3
        from plumb.kernel.attempt_execution import persist_traceback_blob
        from plumb.persistence.session_runtime import RuntimeBusy

        try:
            yield
        except RepositoryBusy as error:
            if isinstance(getattr(error, 'diagnostics', None), dict):
                error.diagnostics.setdefault('phase', 'preparation')
                error.diagnostics.setdefault('process_started', False)
            raise
        except (ExecutorError, RuntimeBusy, sqlite3.Error, MemoryError):
            raise
        except Exception as error:
            # There is no subprocess yet. Record an explicit not_started receipt and release
            # this slot even when preparing files or assembling the request fails.
            tb_ref = persist_traceback_blob(getattr(self, '_evidence', None), task_id, session_id, error)
            try:
                if getattr(self, '_evidence', None) is not None:
                    SessionRuntime(self._evidence, task_id, session_id).record_not_started(
                        phase='preparation',
                        reason=str(error),
                        error_kind='internal_prestart_error',
                        exception_type=type(error).__name__,
                        traceback_ref=tb_ref,
                    )
                diagnostics = {
                    'error_kind': 'internal_prestart_error',
                    'phase': 'preparation',
                    'process_started': False,
                    'turn_start_attempted': False,
                    'exception_type': type(error).__name__,
                    **({'traceback_ref': tb_ref} if tb_ref else {}),
                }
                self._record_executor_error(
                    task_id,
                    session_id,
                    ExecutorError(str(error), cleanup_confirmed=True, diagnostics=diagnostics),
                    0.0,
                    unstarted=True,
                )
            except Exception:
                pass
            raise

    def prepare_session(self, entry, task_id, session_id) -> Path:
        if self._store.load_session(session_id).record.role in (ROLE_EXPERT, ROLE_LEAD):
            prepare_agent(self._store, self._ids, session_id, entry['expert_id'])
        return prepare_session_workspace(
            entry, root=self._store.sessions_root, product_id=self._product_id,
            task_id=task_id, session_id=session_id,
        )

    def session_request(self, task_id, session_id, directory, taskpack_path, *,
                        prompt, output_schema, targets=(), role=ROLE_EXPERT, resource_lock_fd=None,
                        limits=None):
        from plumb.kernel.session_requests import build_request

        return build_request(self, task_id, session_id, directory, taskpack_path,
            prompt=prompt, output_schema=output_schema, targets=targets, role=role,
            resource_lock_fd=resource_lock_fd)

    def _attach_tools(self, request):
        if self._host_tools is None:
            return request
        from plumb.contracts.host_tools import grant_for
        from plumb.executor.preflight import compatible_host_request

        grant = grant_for(self._store, request.task_id) or {}
        local_only = bool(
            not grant.get('node')
            and not grant.get('lab_observation')
            and grant.get('local_session_tools')
        )
        return compatible_host_request(request, self._host_tools.attach(request),
            supports_host_tools=getattr(self._executor, 'supports_host_tools', False),
            local_session_only=local_only)

    def _invalidate_cancel_cache(self, task_id=None, session_id=None):
        lock = getattr(self, '_cancel_lock', None)
        cache = getattr(self, '_cancel_cache', None)
        if lock is None or cache is None:
            return
        with lock:
            if task_id is None and session_id is None:
                cache.clear()
            elif session_id is not None:
                cache.pop((task_id, session_id), None)
            else:
                for key in [item for item in cache if item[0] == task_id]:
                    cache.pop(key, None)

    def _session_cancelled(self, task_id, session_id) -> bool:
        repo = getattr(self._store, '_repo', None)
        in_tx = callable(getattr(repo, '_active_transaction', None)) and repo._active_transaction() is not None
        lock = getattr(self, '_cancel_lock', None)
        if lock is None:
            lock = self._cancel_lock = Lock()
            self._cancel_cache = {}
        cache = self._cancel_cache
        key = (task_id, session_id)
        mono_now = time.monotonic()
        clock_now = self._clock.now() if getattr(self, '_clock', None) is not None else mono_now
        if not in_tx:
            with lock:
                cached = cache.get(key)
                if (cached is not None and mono_now < cached[0]
                        and abs(clock_now - cached[1]) < CANCEL_POLL_INTERVAL_S):
                    return False
        cancelled = self._check_session_cancelled(task_id, session_id, clock_now)
        with lock:
            if cancelled:
                cache.pop(key, None)
            elif not in_tx:
                cache[key] = (mono_now + CANCEL_POLL_INTERVAL_S, clock_now)
        return cancelled

    def _check_session_cancelled(self, task_id, session_id, clock_now) -> bool:
        _ = clock_now
        if execution_block_reason(self._store, task_id):
            return True
        session = self._store.load_session(session_id)
        from plumb.kernel.orchestration_ports import get_orchestration_ports

        if get_orchestration_ports().repair_session_held(self._store, task_id, session_id, session=session):
            return True
        if session is None or session.record.status != statuses.SESSION_RUNNING:
            return True
        return False

    def execute_session(self, request, session_id, *, executor=None):
        started = self._clock.now()
        pub_owner = getattr(getattr(request, 'publish_runtime', None), '__self__', None)
        pending_ids = tuple(getattr(pub_owner, 'initial_ids', ()) or ())
        try:
            result = (executor or self._executor).run(request)
        except ExecutorError as error:
            elapsed_err = self._clock.now() - started
            try:
                run_settlement_write(
                    lambda: self._record_executor_error(
                        request.task_id, session_id, error, elapsed_err,
                        request=request, initial_ids=pending_ids,
                    )
                )
            except RepositoryBusy as busy_err:
                raise FailedSessionWriteBusy(
                    busy_err, error, elapsed_err, initial_ids=pending_ids,
                ) from busy_err
            raise
        elapsed = self._clock.now() - started
        return archive_completed_session(self, request, session_id, result, elapsed), elapsed

    def _archive_result(self, request, session_id, result, elapsed, *, raw_stdout=None,
                        diagnostics=None, cleanup_confirmed=True):
        archive_result(self, request, session_id, result, elapsed, raw_stdout=raw_stdout,
                       diagnostics=diagnostics, cleanup_confirmed=cleanup_confirmed)

    def _record_executor_error(self, task_id, session_id, error, elapsed, *, unstarted=False,
                               request=None, completed_result=None, recorded_at=None,
                               initial_ids=()):
        from plumb.kernel.attempt_execution import _has_uncleaned_session_external_ops
        from plumb.kernel.session_input import reconcile_submitted_session_inputs

        diag = dict(error.diagnostics) if isinstance(error.diagnostics, dict) else {}
        runtime = (
            SessionRuntime(self._evidence, task_id, session_id)
            if getattr(self, '_evidence', None) is not None
            else None
        )
        has_started_evidence = False
        if diag.get('process_started') is True:
            has_started_evidence = True
        elif runtime is not None and callable(getattr(self._evidence, 'exists', None)):
            try:
                has_started_evidence = bool(
                    runtime.read('spawned') is not None or runtime._process_groups()
                )
            except Exception:
                has_started_evidence = False
        if not has_started_evidence:
            try:
                has_started_evidence = _has_uncleaned_session_external_ops(self._store, task_id, session_id)
            except Exception:
                has_started_evidence = False

        zero_partial = (
            error.partial_result is None
            or (
                (error.partial_result.usage.input_tokens or 0) == 0
                and (error.partial_result.usage.output_tokens or 0) == 0
            )
        )
        unstopped_completed = (
            completed_result is not None
            and getattr(completed_result, 'stop_reason', None) is None
        )
        effective_unstarted = bool(
            not unstopped_completed
            and not has_started_evidence
            and (
                unstarted
                or diag.get('process_started') is False
                or (diag.get('turn_start_attempted') is False and zero_partial)
            )
        )
        if effective_unstarted and runtime is not None:
            try:
                runtime.record_not_started(
                    phase=diag.get('phase') or ('preparation' if unstarted else 'pre_start'),
                    reason=str(error),
                    error_kind=diag.get('error_kind'),
                    exception_type=diag.get('exception_type'),
                    traceback_ref=diag.get('traceback_ref'),
                )
            except Exception:
                pass
        if (not error.cleanup_confirmed
                and diag.get('local_process_cleanup_confirmed') is not True
                and runtime is not None):
            try:
                finished_receipt = runtime.read('finished')
            except Exception:
                finished_receipt = None
            if isinstance(finished_receipt, dict) and finished_receipt.get('cleanup_confirmed') is True:
                diag['local_process_cleanup_confirmed'] = True
        effective_error = ExecutorError(
            str(error),
            cleanup_confirmed=error.cleanup_confirmed,
            partial_result=error.partial_result,
            raw_stdout=error.raw_stdout,
            diagnostics=diag,
        )
        effective_elapsed = 0.0 if effective_unstarted else elapsed
        usage = (
            UsageRecord(input_tokens=0, cached_input_tokens=0, output_tokens=0, cost_usd=0.0, complete=True)
            if effective_unstarted
            else UsageRecord()
        )
        failed = (
            completed_result
            or effective_error.partial_result
            or SessionResult(task_id, None, usage, stop_reason='executor_error')
        )
        if effective_unstarted and failed.usage.complete is not True:
            failed = replace(failed, usage=usage)
        if request is not None and effective_error.partial_result is not None:
            already_archived = False
            if runtime is not None:
                try:
                    already_archived = runtime.read('result') is not None
                except Exception:
                    already_archived = False
            if not already_archived:
                # Recovery must see the same observations if the host dies before the accounting
                # transaction; its existing session_accounting marker prevents a second charge.
                self._archive_result(
                    request, session_id, failed, effective_elapsed, raw_stdout=effective_error.raw_stdout,
                    diagnostics={'message': str(effective_error), **diag},
                    cleanup_confirmed=effective_error.cleanup_confirmed,
                )
        elif effective_error.cleanup_confirmed is not True and runtime is not None:
            try:
                if runtime.read('result') is None:
                    snap_ids = _collect_uncleaned_session_external_ids(self._store, task_id, session_id)
                    extra_snap = {}
                    if snap_ids is not None:
                        extra_snap['unconfirmed_external_ops_at_receipt'] = snap_ids
                        if not snap_ids:
                            extra_snap['untracked_cleanup_fault'] = True
                    runtime.append({
                        'phase': 'result',
                        'usage': failed.usage.as_dict(),
                        'elapsed_s': effective_elapsed,
                        'stop_reason': failed.stop_reason,
                        'cleanup_confirmed': effective_error.cleanup_confirmed,
                        **({'thread_id': failed.thread_id} if getattr(failed, 'thread_id', None) else {}),
                        **({'turn_id': failed.turn_id} if getattr(failed, 'turn_id', None) else {}),
                        **extra_snap,
                        'execution_error': {'message': str(effective_error), **diag},
                    })
            except Exception:
                pass

        pub_owner = getattr(getattr(request, 'publish_runtime', None), '__self__', None)
        req_ids = tuple(getattr(pub_owner, 'initial_ids', ()) or ())
        merged_initial_ids = tuple(dict.fromkeys([*req_ids, *(initial_ids or ())]))

        with self._store.transaction(label='kernel.record_executor_error') as store:
            session = store.load_session(session_id)
            if session is None or session.record.status in (statuses.SESSION_FINISHED, statuses.SESSION_BLOCKED):
                return
            if (
                store._repo.load('runtime_failures', session_id) is not None
                and store._repo.load('session_accounting', session_id) is not None
            ):
                return
            now_val = self._clock.now()
            reconcile_submitted_session_inputs(
                store,
                runtime,
                session_id,
                fallback_initial_ids=merged_initial_ids,
                ids=self._ids,
                task_id=task_id,
                now=now_val,
                force_deliver_fallback=(completed_result is not None and completed_result.stop_reason is None),
                result=failed,
            )
            settle_session_usage(
                store, session_id, task_id, failed, effective_elapsed,
                unstarted=effective_unstarted, metering=self._metering is not None,
            )
            session = store.load_session(session_id)
            now_val = self._clock.now()
            failure_now = now_val if recorded_at is None else recorded_at
            failure = record_failure(store, session.record, effective_error, failure_now)
            settle_failed_session(store, session, effective_error, failure, ids=self._ids, now=now_val)
            if session.record.role == ROLE_LEAD and session.record.status == statuses.SESSION_RUNNING:
                settled_sess = store.load_session(session_id)
                if settled_sess is not None and settled_sess.record.status != statuses.SESSION_RUNNING:
                    clear_lead_demand(store, task_id)
            if session.record.work_order_id:
                settled_wo = store.load_work_order(session.record.work_order_id)
                if settled_wo is not None:
                    from plumb.kernel.material_input_state import reconcile_on_static_producer_exit

                    reconcile_on_static_producer_exit(
                        store, self._evidence, self._ids, settled_wo.record,
                        reason=f'Static producer {settled_wo.record.work_order_id} exited on session failure ({settled_wo.record.status}).',
                    )
            rearm_format_after_cleanup(store, session.record, cleanup_confirmed=effective_error.cleanup_confirmed,
                                      diagnostics=effective_error.diagnostics, evidence=self._evidence)
            store.append_decision(self._ids.mint('dec'), {
                'by': 'kernel', 'task_id': task_id, 'session_id': session_id,
                'work_order_id': failure['work_order_id'], 'failure_id': session_id,
                'disposition': gates.BLOCKED, 'reason': str(effective_error),
            })
            diag_error_kind = (effective_error.diagnostics or {}).get('error_kind')
            failure_error_kind = failure.get('error_kind')
            if (failure.get('work_order_id')
                    and diag_error_kind not in _TRANSIENT_NO_ROLLBACK_ERROR_KINDS
                    and failure_error_kind not in _TRANSIENT_NO_ROLLBACK_ERROR_KINDS):
                failed_wo = store.load_work_order(failure['work_order_id'])
                if failed_wo is not None:
                    self._rollback_dynamic_prober_verifying(
                        store, failed_wo.record, reason=f'executor_error: {effective_error}',
                    )
            finish_stopped_task(store, task_id)
        if failure.get('repository_busy_exhausted') or not effective_error.cleanup_confirmed:
            self._invalidate_cancel_cache(task_id)

    # ---- helpers -----------------------------------------------------------
    @staticmethod
    def _has_dynamic_verification_artifact(artifacts) -> bool:
        return any(
            isinstance(item, dict)
            and str(item.get('relative_path', '')).lstrip('/') == 'dynamic_verification_result.json'
            for item in (artifacts or ())
        )

    @staticmethod
    def _rollback_dynamic_prober_verifying(store, work, *, reason: str = '') -> None:
        if work is None or getattr(work, 'expert_id', '') != 'dynamic_prober':
            return
        from plumb.kernel.vuln_ledger import VulnLedgerReducer

        VulnLedgerReducer.rollback_verifying(
            store, work.task_id, work.work_order_id, reason=reason,
        )
    @staticmethod
    def _work_role(work):
        from plumb.kernel.goal_review import is_goal_review

        if is_goal_review(work):
            # Reuse the read-only Delivery transport, not Lead's planning tools or its lane.
            return ROLE_EXPERT
        if work.operation == 'execute_fixture':
            return 'experiment'
        if work.exit_review_for and work.expert_id == 'conductor':
            return ROLE_LEAD
        return ROLE_EXPERT

    def _open_session(self, work_order: WorkOrder, task_id: str, *, store) -> Stored[Session]:
        identifier = self._ids.mint('sess')
        contract = claim_format_session(store, work_order, identifier, evidence=self._evidence) or {
            **session_contract(work_order), 'logical_delivery_id': identifier,
            'delivery_round': next_delivery_round(store, work_order),
        }
        eff_policy = self.effective_scheduling_policy(task_id)
        session = Session(
            session_id=identifier,
            work_order_id=work_order.work_order_id,
            task_id=task_id,
            role=self._work_role(work_order),
            status=statuses.SESSION_RUNNING,
            provider_id=eff_policy.provider_id,
            **contract,
        )
        store.create_session(session)
        claim_retry(store, session)
        record_claim(store, task_id, eff_policy.provider_id, self._clock.now(), policy=eff_policy)
        stored = store.load_session(session.session_id)
        if session.role != 'experiment':
            self.register_runtime(session, attempt=work_order.attempts)
            prepare_agent(store, self._ids, session.session_id, work_order.expert_id)
            stored = store.load_session(session.session_id)
        return self._lease.grant(stored, owner=f'round:{task_id}', store=store)

    def register_runtime(self, session, *, attempt=None):
        SessionRuntime(self._evidence, session.task_id, session.session_id).append({
            'phase': 'registered', 'role': session.role, 'started_at': self._clock.now(),
            'attempt': attempt,
            'protocol': getattr(self._executor, 'runtime_protocol', None),
        })

    def lease_session(self, session_id, *, store):
        session = store.load_session(session_id)
        self.register_runtime(session.record)
        eff_policy = self.effective_scheduling_policy(session.record.task_id)
        record_claim(store, session.record.task_id, eff_policy.provider_id, self._clock.now(),
                     policy=eff_policy)
        return self._lease.grant(session, owner=f'session:{session_id}', store=store)

    def _capacity(self) -> int:
        return max(0, self._max_inflight - len(self._store.list_inflight_sessions()))

    def has_active(self, task_id):
        return (self._parallel.has_owned(task_id) or self._parallel.has_completed(task_id)
                or any(row.record.task_id == task_id for row in self._store.list_inflight_sessions()))

    def has_pending_completions(self, task_id):
        """Whether completed expert results are waiting for the next round to consume.

        ``has_active`` deliberately treats queued completions as active so callers do not
        release invocation ownership. Scheduling, however, must distinguish that state from
        a still-running session and call ``run_round`` to consume the completion queue.
        """
        return self._parallel.has_completed(task_id)

    def has_startup_retry(self, task_id, *, include_lead=False):
        return has_startup_retry(self._store, task_id, include_lead=include_lead, now=self._clock.now())

    def _check_completion_errors_only(self, task_id):
        peeked = self._parallel.peek_completed(task_id)
        if not any(item.error is not None for item in peeked):
            return
        taken = list(self._parallel.take_completed(task_id))
        if not any(item.error is not None for item in taken):
            self._parallel.restore_completed(task_id, taken)
            return
        try:
            self._raise_completion_errors(task_id, taken)
        except (RuntimeBusy, RepositoryBusy):
            if taken:
                self._parallel.restore_completed(task_id, taken)
            raise

    def wait_for_activity(self, task_id, timeout=0.1):
        if input_wait_reason(self._store, task_id):
            self._check_completion_errors_only(task_id)
        self._parallel.wait(task_id, timeout)

    def drain_active(self, task_id):
        from plumb.kernel.host_waits import reconcile_host_waits
        from plumb.kernel.orchestration_ports import get_orchestration_ports

        self._parallel.drain(task_id)
        completed = [
            item for item in self._parallel.take_completed(task_id)
            if getattr(item, 'disposition', None) != SETTLEMENT_BUSY_DISPOSITION
        ]
        try:
            self.reconcile_inflight(task_id)
        except (RuntimeBusy, RepositoryBusy):
            pass
        try:
            with self._store.transaction() as store:
                get_orchestration_ports().reconcile_holds(store, self._ids, task_id)
                reconcile_host_waits(store, self._ids, task_id)
                finish_stopped_task(store, task_id)
        except RepositoryBusy:
            pass
        if error := next((item.error for item in completed if item.error), None):
            raise error

    def collect_completed(self, task_id):
        self._check_completion_errors_only(task_id)

    def interrupt_task(self, task_id, *, source='coordinator_interrupted', error_type=None,
                       reason=None, session_id=None, failure_id=None):
        """An interrupted coordinator must cancel its children before waiting for them."""
        from plumb.kernel.orchestration_ports import get_orchestration_ports
        from plumb.kernel.pause import pause_request

        reconcile_holds = get_orchestration_ports().reconcile_holds

        self._invalidate_cancel_cache(task_id)
        now = self._clock.now()
        with self._store.transaction() as store:
            task = store.load_task(task_id)
            if task.record.status != statuses.RUNNING:
                return
            store.save_task(Stored(task.record.with_status(statuses.PAUSING), task.revision))
            for row in store.list_work_orders(task_id):
                if row.record.status in (statuses.PENDING, statuses.WAITING):
                    store.save_work_order(Stored(row.record.with_status(statuses.PAUSED), row.revision))
            decision = pause_request(
                task_id,
                source,
                now,
                error_type=error_type,
                reason=reason,
                session_id=session_id,
                failure_id=failure_id,
            )
            store.append_decision(self._ids.mint('dec'), decision)
            event = {
                'kind': 'coordinator_interrupted',
                'task_id': task_id,
                'source': source,
                'reason': decision['reason'],
            }
            if error_type:
                event['error_type'] = error_type
            if session_id:
                event['session_id'] = session_id
            if failure_id:
                event['failure_id'] = failure_id
            store.append_event(self._ids.mint('evt'), event)
            finish_stopped_task(store, task_id)
            reconcile_holds(store, self._ids, task_id)

    def owned_task_ids(self):
        return set(self._parallel.task_ids())

    def shutdown(self, *, wait: bool = True):
        # The service pauses its owned tasks and cleans their resources before closing workers.
        self._parallel.shutdown(wait=wait)
        if wait:
            for task_id in self.owned_task_ids():
                self.drain_active(task_id)

    def mount_report(self, task_id=None):
        with self._mount_lock:
            if load := getattr(self._mount, 'mount_report', None):
                return load(product_id=self._product_id, task_id=task_id)
            # Controlled/public callable injections retain the original one-mount seam.
            if self._mounted_report is None:
                self._mounted_report = self._mount(product_id=self._product_id)
            return self._mounted_report

    def knowledge_supply_status(self, task_id):
        status = getattr(self._mount, 'status', None)
        return status(product_id=self._product_id, task_id=task_id) if status else None

    def _requeue_reaped(self, reaped: tuple[str, ...]) -> None:
        from plumb.kernel.attempt_execution import _has_uncleaned_session_external_ops

        # A reclaimed session's work order goes back to pending if attempts remain, else blocked.
        # Sessions already settled via runtime_failures keep their authoritative work-order state.
        for session_id in reaped:
            if self._store._repo.load('runtime_failures', session_id) is not None:
                continue
            session = self._store.load_session(session_id)
            if session is None:
                continue
            task = self._store.load_task(session.record.task_id)
            if task is None or task.record.status != statuses.RUNNING:
                continue
            work_order = self._store.load_work_order(session.record.work_order_id)
            if work_order is None:
                continue
            has_uncleaned_ext = _has_uncleaned_session_external_ops(
                self._store, session.record.task_id, session_id,
            )
            status = (
                statuses.PENDING
                if not has_uncleaned_ext and attempt_failures(self._store, work_order.record) < self._max_attempts
                else statuses.BLOCKED
            )
            self._store.save_work_order(
                Stored(work_order.record.with_status(status), work_order.revision)
            )
            if status == statuses.BLOCKED:
                self._rollback_dynamic_prober_verifying(
                    self._store, work_order.record, reason='reaped dynamic_prober exhausted attempts',
                )

    def _pack_budget(self, task_id: str) -> Budget:
        body = self._store.load_budget(task_id)[0]
        task = self._store.load_task(task_id).record
        ledger = BudgetLedger.from_dict(body, task.budget)
        return Budget.from_dict(ledger.remaining())
