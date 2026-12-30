"""Bind native execution to an authorized author work order and a confirmed pause."""

from dataclasses import replace

from plumb.contracts.executor import CapabilityRequest, FeatureSet
from plumb.kernel import statuses
from plumb.kernel.agents import AGENTS


def attach_native_goal(
    store,
    session,
    request,
    *,
    work=None,
    default_enabled: bool = False,
    supports_host_tools: bool = False,
):
    task = store.load_task(session.task_id).record
    structured_ready = bool(
        supports_host_tools
        and not request.lab_observation_mode
        and (request.dynamic_tools or request.tool_profile == 'structured')
    )
    goal_enabled = bool(task.goal_criteria) or (bool(default_enabled) and structured_ready)
    if (
        not goal_enabled
        or request.role != 'expert'
        or session.repair_of_session_id
        or getattr(request, 'finalization_only', False)
        or request.tool_profile in ('format_repair', 'lead', 'dialogue')
    ):
        return request
    if work is None:
        work = store.load_work_order(session.work_order_id).record
    if not _is_author(store, work):
        return request
    objective = (
        f'Complete authorized Plumb work order {work.work_order_id} for task {work.task_id}. '
        'The current taskpack contains the full immutable goal, acceptance criteria and scope. '
        'Produce a candidate Delivery supported by evidence; Plumb independently decides acceptance. '
        'Do not set a token budget. Report unresolved requirements honestly.'
    )
    capability = request.capability_request or CapabilityRequest()
    features = capability.features
    required = features.required if 'native_goal' in features.required else (*features.required, 'native_goal')
    params = tuple(pair for pair in features.parameters if pair[0] != 'native_goal_objective')
    requested = FeatureSet(
        required=required,
        optional=features.optional,
        parameters=(*params, ('native_goal_objective', objective)),
    )
    saved = _resumable_goal(store, session)
    return replace(request,
        capability_request=replace(capability, transport='app-server', features=requested),
        native_goal_resume=saved,
        thread_id=saved['thread_id'] if saved else request.thread_id,
        prior_tool_contract=saved['tool_contract'] if saved else request.prior_tool_contract,
        native_goal_pause_requested=lambda: store.load_task(session.task_id).record.status
            in (statuses.PAUSING, statuses.PAUSED))


def _is_author(store, work):
    if (
        work.exit_review_for
        or getattr(work, 'acceptance_scope', 'research') == 'delivery_repair'
        or work.expert_id.startswith('review_')
        or work.research_stage.endswith(':challenge')
    ):
        return False
    return not any(row.get('kind') == 'goal_verification_requested'
                   and row.get('work_order_id') == work.work_order_id
                   for row in store.list_events(work.task_id, kinds=('goal_verification_requested',)))


def _resumable_goal(store, session):
    if session.agent_id is None:
        return None
    agent = store._repo.load(AGENTS, session.agent_id)[0]
    saved = agent.get('native_goals', {}).get(session.work_order_id)
    if not saved or saved['work_order_id'] != session.work_order_id:
        return None
    if saved['action'] != 'paused' or not saved['cleanup_confirmed']:
        return None
    previous = store.load_session(saved['source_session_id']).record
    if previous.status not in (statuses.SESSION_FINISHED, statuses.SESSION_BLOCKED):
        return None
    return saved


def record_native_goal(store, session_id, event):
    with store.transaction() as transaction:
        session = transaction.load_session(session_id).record
        if session.agent_id is None:
            return
        agent, revision = transaction._repo.load(AGENTS, session.agent_id)
        if agent.get('active_session_id') != session_id:
            return
        saved = {
            key: event[key]
            for key in (
                'action', 'thread_id', 'goal', 'tool_contract',
                'cleanup_confirmed', 'usage_total', 'usage_complete',
                'parent_baseline_complete', 'child_usage_incomplete',
            )
            if key in event
        }
        saved.update(work_order_id=session.work_order_id, source_session_id=session_id)
        # Shared experts may visit another work order while this one's goal remains paused.
        goals = {**agent.get('native_goals', {}), session.work_order_id: saved}
        transaction._repo.save(AGENTS, session.agent_id, {**agent, 'native_goals': goals}, revision)
