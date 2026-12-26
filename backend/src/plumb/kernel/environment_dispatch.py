"""Kernel-level environment and dependency dispatch readiness predicate."""

from plumb.contracts.deployment_compatibility import (
    compatibility_status, environment_phase, has_compatibility_plan, plan_review_reason,
)
from plumb.contracts.deployment_policy import isolated_planning, lead_managed
from plumb.contracts.environment import environment_for, research_order_reason, work_purpose


def dispatch_ready(store, work):
    return not dispatch_block_reason(store, work)


def dispatch_block_reason(store, work):
    from plumb.kernel.format_recovery import local_format_continuation_pending
    from plumb.kernel.wait_classification import classification_dispatch_allowed
    from plumb.kernel.external_input import block_reason
    from plumb.kernel.runtime_prerequisites import block_reason as runtime_gap_reason
    from plumb.kernel.work_dependencies import dependency_block_reason
    from plumb.kernel.prerequisites import consumer_block_reason, has_prepared_material

    if classification_dispatch_allowed(store, work) or local_format_continuation_pending(store, work):
        return ''
    if reason := (block_reason(store, work) or runtime_gap_reason(store, work)):
        return reason
    if reason := consumer_block_reason(store, work):
        return reason
    if reason := dependency_block_reason(store, work):
        return reason
    state = environment_for(store, work.task_id)
    if lead_managed(state):
        return ''
    if isolated_planning(state) and work_purpose(work) == 'environment':
        return ''
    purpose = work_purpose(work)
    phase = environment_phase(work, state)
    if reason := research_order_reason(state, purpose, work=work):
        return reason
    if purpose == 'dynamic' and work.expert_id == 'api_extractor':
        return '接口提取只读代码、配置与既有证据；运行验证应由 dynamic_prober 承担。'
    if isolated_planning(state):
        if purpose == 'dynamic' and state['status'] != 'ready':
            return '等待目标服务通过实际就绪检查，再开始动态研究。'
        return ''
    if purpose == 'dynamic' and (not state or state['status'] != 'ready'
                                 or compatibility_status(state) != 'compatible'):
        return '等待目标服务通过实际就绪检查，再开始动态研究。'
    if purpose == 'dynamic' and state and (reason := plan_review_reason(store, state)):
        return reason
    if (purpose == 'static' and state and not state['material_ready']
            and getattr(work, 'expert_id', '') != 'extractor'
            and not getattr(work, 'material_requirements', ())
            and getattr(work, 'production_kind', '') != 'preparation_plan'):
        return '等待材料准备完成并确认文件可读取，再开始静态研究。'
    if (state and not isolated_planning(state) and phase in ('planner', 'planning', 'identification')
            and (state['material'] is not None or phase == 'planning') and not state['material_ready']
            and not has_prepared_material(store, work)
            and state['status'] not in ('blocked', 'static_only')):
        return '等待材料准备完成，再制定安装或复用方案。'
    if (state and not isolated_planning(state) and phase in ('deployment', 'compatibility')
            and not state['material_ready']):
        return '等待当前材料重新读取并确认可用，再继续环境准备或安装。'
    if state and phase in ('deployment', 'compatibility') and not has_compatibility_plan(state):
        return '等待安装或复用方案补齐运行方式、产品要求与环境兼容性检查，再执行部署准备。'
    if state and phase in ('deployment', 'compatibility') and (reason := plan_review_reason(store, state)):
        return reason
    if state and phase == 'deployment' and compatibility_status(state) != 'compatible':
        return '等待兼容性准备与实际环境观测确认，再执行安装或复用方案。'
    return ''


def active_environment_holds(store) -> list[dict]:
    """Return unreleased cross-task ``environment_change_held`` event bodies."""
    events = store._repo.list_collection(
        'events', kinds=('environment_change_held', 'environment_change_released'),
    )
    if not events:
        return []
    released = {row['hold_id'] for _, row, _ in events if row.get('kind') == 'environment_change_released'}
    return [
        row for _, row, _ in events
        if row.get('kind') == 'environment_change_held' and row.get('hold_id') not in released
    ]


def should_invalidate_environment_on_control(
    store,
    task_id: str,
    *,
    include_uncleaned_ops: bool = True,
) -> bool:
    """Return True when pause/takeover interrupts an environment-mutating or uncleaned action."""
    from plumb.contracts.io_registry import PortType
    from plumb.kernel.effective_tags import ENVIRONMENT_CHANGING_EXPERTS, is_environment_changing
    from plumb.kernel.port_bus import list_packets

    env_state = environment_for(store, task_id)
    env_ready = (
        bool(env_state and (env_state.get('status') == 'ready' or env_state.get('service_ready') is True))
        or bool(list_packets(store, task_id, port_type=PortType.RUNTIME_ENV_STATE))
    )
    if not env_ready:
        return True

    for stored_sess in store.list_inflight_sessions():
        sess = stored_sess.record
        if sess.task_id != task_id or sess.role != 'expert':
            continue
        wo_stored = store.load_work_order(sess.work_order_id)
        if wo_stored is None:
            continue
        work = wo_stored.record
        if is_environment_changing(work) or work.expert_id in ENVIRONMENT_CHANGING_EXPERTS:
            return True

    if any(h.get('task_id') == task_id for h in active_environment_holds(store)):
        return True

    if include_uncleaned_ops:
        from plumb.kernel.attempt_execution import has_unreconciled_task_failure_cleanups

        for _key, row, _rev in store._repo.list_collection('application_resources', task_id=task_id):
            if row.get('cleanup_confirmed') is not True:
                return True
        for _key, row, _rev in store._repo.list_collection(
                'lab_operations', task_id=task_id, cleanup_confirmed=False):
            if row.get('cleanup_confirmed') is not True:
                return True
        if has_unreconciled_task_failure_cleanups(store, task_id):
            return True

    return False
