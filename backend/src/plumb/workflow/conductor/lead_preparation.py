"""Freeze one planning brief with its input identities before attaching callback tools."""

from dataclasses import replace

from plumb.contracts.environment import environment_for
from plumb.contracts.research_experts import task_dispatchable_roster
from plumb.kernel import statuses
from plumb.kernel.dialogue_admission import input_snapshot
from plumb.kernel.expert_policy import expert_policy, bounded_budget
from plumb.kernel.impact_basis import admission_read_scope
from plumb.kernel.store import store_read_scope
from plumb.kernel.taskpack_builder import find_expert_entry
from plumb.workflow.conductor.external_input import resolution_available
from plumb.workflow.conductor.goal import REVIEWER
from plumb.workflow.conductor.impact import build_turn_payload, freeze_turn, turn_for
from plumb.workflow.conductor.lab_admission import planning_brief
from plumb.workflow.conductor.lead_format import lead_schema
from plumb.workflow.conductor.lead_knowledge import required_knowledge
from plumb.workflow.conductor.lead_taskpack import CONDUCTOR_EXPERT_ID, build_lead_taskpack
from plumb.workflow.conductor.leader_inputs import REVIEW_ONLY_BRIEF, product_phase_line
from plumb.workflow.conductor.plan_correction import correction_brief
from plumb.workflow.conductor.plan_results import planning_results
from plumb.workflow.conductor.repair_resolution import repair_candidates
from plumb.workflow.conductor.supervision import planning_context
from plumb.workflow.conductor.planning_inputs import remember_inputs, retry_inputs
from plumb.workflow.conductor.planning_protocol import choice_brief, compute_choices, freeze_choices
from plumb.workflow.conductor.tool_protocol_recovery import recovery_brief, recovery_context


def _preassemble_lead_snapshot(conductor, report, task_id, session_id, immutable: bool,
                               feedback: str, review_only: bool):
    repo = getattr(conductor._store, '_repo', None)
    ver_fn = getattr(repo, 'task_version', None)
    if not callable(ver_fn):
        return None
    pinned_ver = ver_fn(task_id)
    now = conductor._kernel._clock.now()
    with store_read_scope(conductor._store, task_id), \
            admission_read_scope(conductor._store, task_id, now=now):
        context, persist_choices = _context(
            conductor, conductor._store, session_id, review_only, persist=False, now_override=now,
        )
        pack, suffix, schema = _brief(conductor, conductor._store, report, context, immutable, feedback)
        turn_payload = build_turn_payload(
            conductor._store, context['session'],
            now=context['now'], interval_s=conductor._supervision_interval_s,
        )
        inputs_payload = (
            None if context['session'].repair_of_session_id else {
                'kind': 'planning_input_snapshot', 'task_id': task_id,
                'session_id': context['session'].session_id, 'simulation': True,
                'review_only': context['review_only'],
                'inputs': [list(row) for row in sorted(retry_inputs(conductor._store, task_id), key=repr)],
            }
        )
    return pinned_ver, context, pack, suffix, schema, persist_choices, turn_payload, inputs_payload


def prepare_lead(conductor, report, task_id, session_id, descriptor, research_inputs, feedback, review_only):
    kernel = conductor._kernel
    entry = find_expert_entry(report, CONDUCTOR_EXPERT_ID)
    policy = expert_policy(entry)
    immutable = bool(research_inputs)
    with kernel.preparing_session(task_id, session_id):
        # Agent/workspace preparation writes through the root store, before the snapshot lock.
        directory = kernel.prepare_session(entry, task_id, session_id)
        context = pack = suffix = schema = None
        for pre_attempt in range(3):
            pre = _preassemble_lead_snapshot(
                conductor, report, task_id, session_id, immutable, feedback, review_only,
            )
            with conductor._store.transaction(label='conductor.prepare_lead') as store:
                ver_fn = getattr(getattr(store, '_repo', None), 'task_version', None)
                if pre is not None and callable(ver_fn) and ver_fn(task_id) == pre[0]:
                    _, context, pack, suffix, schema, persist_choices, turn_payload, inputs_payload = pre
                    if persist_choices and context['choices'] is not None:
                        store.append_event('lead-choices-' + context['session'].session_id, context['choices'])
                    if turn_payload is not None:
                        turn_id = conductor._ids.mint('lead-turn')
                        store.append_event(turn_id, {'id': turn_id, **turn_payload})
                    if inputs_payload is not None:
                        store.append_event('planning-inputs-' + context['session'].session_id, inputs_payload)
                    break
                if pre is not None and callable(ver_fn) and pre_attempt < 2:
                    continue
                context, _ = _context(conductor, store, session_id, review_only, persist=True)
                pack, suffix, schema = _brief(conductor, store, report, context, immutable, feedback)
                freeze_turn(store, conductor._ids, context['session'], now=context['now'],
                            interval_s=conductor._supervision_interval_s)
                remember_inputs(store, context['session'], review_only=context['review_only'])
                break
        pack = replace(pack, budget=bounded_budget(pack.budget, policy))
        path = pack.write(directory)
        prompt = path.read_text(encoding='utf-8') + suffix
        if not context['session'].repair_of_session_id:
            prompt += required_knowledge(directory, pack.capability.must_read)
        request = kernel.session_request(task_id, session_id, directory, path, role='lead',
            prompt=prompt, output_schema=schema, resource_lock_fd=descriptor, limits=policy['budget'])
        if recovery_context(conductor._store, context['session']) is not None:
            request = replace(request, thread_id=None, prior_tool_contract=None)
        return request, context


def _context(conductor, store, session_id, review_only, *, persist: bool = True, now_override=None):
    session = store.load_session(session_id).record
    task_id = session.task_id
    now = conductor._kernel._clock.now() if now_override is None else now_override
    notes, advice, input_ids, count, review_only = conductor._lead_input_snapshot(
        task_id, session, review_only, store=store)
    ev = getattr(conductor._kernel, '_evidence', None)
    if persist:
        choices, persist_choices = freeze_choices(store, session, evidence=ev), False
    else:
        choices, persist_choices = compute_choices(store, session, evidence=ev)
    context = {'session': session, 'now': now, 'results': planning_results(store, session),
        'choices': choices,
        'supervision': planning_context(store, session, now, conductor._supervision_interval_s),
        'dialogue': input_snapshot(store, task_id),
        'generation': (environment_for(store, task_id) or {}).get('generation'),
        'completed': tuple(row.record.work_order_id for row in store.list_work_orders(task_id)
                           if row.record.status == statuses.COMPLETED),
        'notes': notes, 'advice': advice, 'input_ids': input_ids,
        'note_count': count, 'review_only': review_only}
    original = turn_for(store, task_id, session.repair_of_session_id) if session.repair_of_session_id else None
    if original:
        context['generation'] = original['basis']['environment_generation']
        context['dialogue'] = tuple(tuple(row) for row in original['basis']['dialogue'])
    return context, persist_choices


def _brief(conductor, store, report, context, immutable, feedback):
    session, review_only = context['session'], context['review_only']
    task_id, input_ids = session.task_id, context['input_ids']
    eff_sched_fn = getattr(conductor._kernel, 'effective_scheduling_policy', None)
    sched_policy = eff_sched_fn(task_id) if callable(eff_sched_fn) else conductor._kernel.scheduling
    pack = build_lead_taskpack(report, task_id=task_id, lead_session_id=session.session_id,
        store=store, notes=context['notes'], host_capabilities=not immutable,
        scheduling=sched_policy, leader_inputs=context['advice'],
        evidence=conductor._kernel._evidence, supervision_now=context['now'],
        supervision_interval_s=conductor._supervision_interval_s,
        supervision_context=context['supervision'])
    if review_only:
        pack = replace(pack, inputs=(*pack.inputs, REVIEW_ONLY_BRIEF, product_phase_line(store, task_id)))
    if feedback:
        _recovery_prefixes = (
            'Host Lead execution recovery:',
            'Host Lead empty-output recovery:',
            'Host Lead malformed-output recovery:',
        )
        prefix = '' if feedback.startswith(_recovery_prefixes) else 'Previous planning output was rejected; correct its format: '
        pack = replace(pack, inputs=(*pack.inputs, prefix + feedback))
    pack = replace(pack, delivery_contract_version=session.delivery_contract_version)
    if context['choices'] is not None:
        pack = replace(pack, inputs=tuple(line for line in pack.inputs
            if not line.startswith('plan_contract: use declared plan/v1 keys only')))
    suffix = (correction_brief(store, task_id, evidence=conductor._kernel._evidence,
                              version=session.delivery_contract_version) + planning_brief(store, task_id)
              + recovery_brief(store, session) + choice_brief(context['choices']))
    if immutable:
        operation = ('the host supplies operation="research"' if session.delivery_contract_version >= 5
                     else 'use operation="research"')
        suffix += ('\nResearch proposals use targets=[]; ' + operation + '. Experts receive '
                   'authorized immutable artifact and observation inputs; keep those references fixed.')
    task = store.load_task(task_id).record
    roster = task_dispatchable_roster(
        report,
        goal=task.goal,
        goal_criteria=task.goal_criteria,
        goal_reviewer=REVIEWER,
    )
    has_repairs = (
        bool(context['choices'].get('repair_candidates'))
        if isinstance(context.get('choices'), dict) and 'repair_candidates' in context['choices']
        else bool(repair_candidates(store, task_id, evidence=conductor._kernel._evidence))
    )
    schema = lead_schema(session, input_ids=input_ids, review_only=review_only, roster=roster,
        planning_choices=context['choices'],
        input_resolutions_allowed=not immutable and not review_only
        and resolution_available(store, task_id, input_ids),
        repair_resolutions_allowed=not immutable and not review_only and has_repairs)
    return pack, suffix, schema
