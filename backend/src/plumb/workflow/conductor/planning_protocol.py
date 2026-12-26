"""Freeze host-owned planning choices without changing historical sessions."""

import json

from plumb.kernel.research_contract import contract_for
from plumb.kernel.store import find_latest_task_event

VERSION = 6
ACTIVATED = 'lead_protocol_activated'
CHOICES = 'lead_planning_choices'


def protocol_version(store, task_id):
    contract = contract_for(store, task_id)
    if contract is None:
        return 3
    latest = find_latest_task_event(store, task_id, kinds=(ACTIVATED,))
    return latest['version'] if latest else contract.get('planning_contract_version', 4)


def activate_protocol(store, ids, task_id, now):
    if contract_for(store, task_id) is None or protocol_version(store, task_id) >= VERSION:
        return
    store.append_event(ids.mint('evt'), {
        'kind': ACTIVATED, 'task_id': task_id, 'version': VERSION,
        'recorded_at': now, 'reason': 'Explicit continuation activates host-assembled planning.',
        'simulation': True,
    })


def choices_for(store, session):
    source = session.repair_of_session_id or session.session_id
    repo = getattr(store, '_repo', None)
    if repo is not None:
        loaded = repo.load('events', 'lead-choices-' + source)
        if loaded and isinstance(loaded[0], dict):
            row = loaded[0]
            if (row.get('kind') == CHOICES
                    and row.get('task_id') == session.task_id
                    and row.get('session_id') == source):
                return row
        return None
    return find_latest_task_event(
        store, session.task_id, kinds=(CHOICES,),
        predicate=lambda row: row.get('session_id') == source,
    )


def compute_choices(store, session, *, evidence=None) -> tuple[dict | None, bool]:
    """Build planning choices without writing; returns ``(choices, is_new_to_persist)``."""
    if session.delivery_contract_version < 5:
        return None, False
    if previous := choices_for(store, session):
        return previous, False
    if session.repair_of_session_id:
        raise ValueError('The original Lead session has no frozen planning choices.')
    from plumb.kernel.environment_responsibility import instance_choices
    from plumb.kernel.runtime_prerequisites import gap_routing_view
    from plumb.workflow.conductor.repair_resolution import repair_candidates

    gaps = gap_routing_view(store, session.task_id)
    choices = {
        'kind': CHOICES, 'task_id': session.task_id, 'session_id': session.session_id,
        'version': session.delivery_contract_version, 'simulation': True,
        'gaps': {gap_reference(row): row for row in gaps},
        'instances': {row['host_observation_id']: row for row in instance_choices(store, session.task_id)},
        'replacements': _replacement_choices(store, session.task_id),
        'repair_candidates': repair_candidates(store, session.task_id, evidence=evidence),
    }
    if session.delivery_contract_version >= 6:
        from plumb.kernel.port_publication import has_port_bus

        choices['material_mode'] = 'portbus' if has_port_bus(store, session.task_id) else 'legacy'
        if choices['material_mode'] == 'portbus':
            from plumb.kernel.port_material_catalog import material_navigation

            choices['materials'] = material_navigation(store, session.task_id)
    return choices, True


def freeze_choices(store, session, *, evidence=None):
    choices, should_persist = compute_choices(store, session, evidence=evidence)
    if should_persist and choices is not None:
        store.append_event('lead-choices-' + session.session_id, choices)
    return choices


def _replacement_choices(store, task_id):
    from plumb.contracts.plan import ProposedWorkOrder
    from plumb.kernel.work_replacement import inherit_replacement, replacement_problem

    choices = {}
    for stored in store.list_work_orders(task_id):
        work = stored.record
        if work.status not in ('blocked', 'waiting'):
            continue
        proposal = ProposedWorkOrder('', '', 0, replacement_of=work.work_order_id,
                                     replacement_reason='Frozen replacement eligibility check.')
        proposal = inherit_replacement(store, task_id, proposal)
        if not replacement_problem(store, task_id, proposal):
            choices[work.work_order_id] = {'status': work.status, 'expert_id': work.expert_id}
    return choices


def gap_reference(row):
    return '/'.join((row['consumer_work_order_id'], row['request_id'], row['gap_id']))


def choice_brief(choices):
    if choices is None:
        return ''
    return ('\nplanning_choices: ' + json.dumps(choices, ensure_ascii=False)
            + '\nUse gap_ref and instance_ref from this frozen view. The host supplies consumer '
              'identities and work types. Material criterion_indexes are zero-based positions '
              'in that proposal\'s acceptance; never repeat criterion text. Existing work uses '
              'only {work_order_id}; a WAITING reference does not release its wait. '
              'Compact replacement_of selects only from replacements in this frozen view; '
              'running work is not replaceable. Eligibility is checked again at commit.\n'
            + _material_brief(choices))


def _material_brief(choices):
    if choices.get('version', 5) < 6 or choices.get('material_mode') != 'portbus':
        return ''
    return ('The host owns the material catalog and all product/source/path identities. '
            'Use declared port_bindings to select accepted packet inputs when necessary; '
            'otherwise the host resolves the expert input slots. Do not submit materials_index '
            'or relabel a surface map as an interface identity inventory. A blocked consumer '
            'needs its actual input condition resolved, not a new index or work-order name.\n')
