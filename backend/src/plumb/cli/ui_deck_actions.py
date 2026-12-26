"""Card-deck action execution and inline form submission handlers for ChatUICore."""

from __future__ import annotations

from pathlib import Path
import shlex

from plumb.cli.card_deck import validate_inline_form
from plumb.cli.i18n import tr
from plumb.contracts.callable_compat import supports_kwarg


def _dispatch_card_action_id(core, card, aid: str, meta: dict) -> str:
    if aid == 'authorize_confirm':
        configured = core._configured_roots_for_form()
        roots = (str(Path.cwd()),) if configured is None else configured
        core.controller.save_configuration_roots(shlex.join(roots), action_metadata=meta)
        core.deck.blur()
        return 'authorized'
    if aid == 'authorize_edit':
        core.deck.open_config_form(core._configured_roots_for_form(), action_metadata=meta)
        return 'editing_auth'
    if aid == 'authorize_cancel':
        cancel_fn = getattr(core.controller, 'cancel_authorization', None)
        if callable(cancel_fn):
            cancel_fn()
        else:
            core.controller.authorization_action = None
        core.deck.blur()
        return 'cancelled'
    if aid == 'external_input_fill':
        core.deck.open_external_input_form(card)
        return 'filling_external_input'
    if aid == 'proposal_apply':
        core.controller.apply_action(
            meta.get('action', 'start'),
            text=meta.get('text', ''),
            criteria=tuple(meta.get('criteria', ())),
            message_id=meta.get('message_id'),
            proposal_turn_id=meta.get('proposal_turn_id'),
        )
        core.deck.blur()
        return 'proposal_applied'
    return _dispatch_recovery_or_reply_action(core, card, aid, meta)


def _dispatch_recovery_or_reply_action(core, card, aid: str, meta: dict) -> str:
    if aid == 'continue_research':
        core.controller.continue_run()
        core.deck.blur()
        return 'research_continued'
    if aid == 'dismiss_task_recovery':
        dismiss_fn = getattr(core.controller, 'dismiss_task_recovery', None)
        if callable(dismiss_fn):
            dismiss_fn(card.card_id)
        core.deck.blur()
        return 'recovery_dismissed'
    if aid == 'retry_message':
        core.controller.retry_pending_message(meta['message_id'])
        core.deck.blur()
        return 'retried'
    if aid == 'resume_pending_reply':
        core.controller.resume_pending_reply()
        core.deck.blur()
        return 'reply_resumed'
    if aid == 'dismiss_message':
        core.controller.dismiss_pending_message(meta['message_id'])
        core.deck.blur()
        return 'dismissed'
    return 'noop'


def execute_card_action(core, action_key: str) -> str:
    """Execute an explicit action on the visible card; strictly refuses blind overlay actions."""
    if core.deck.active_surface != 'card':
        return 'blocked_by_overlay'
    card = core.deck.current_card
    if card is None:
        return 'no_card'
    action = next((a for a in card.actions if a.key == action_key), None)
    if action is None:
        return 'ignored'
    return _dispatch_card_action_id(core, card, action.action_id, card.metadata)


def _submit_onboard_model_step(core, value: str) -> str:
    ep = core.controller.save_onboard_model(value)
    summary = (
        f"{ep['base_url']} ({ep['model']} · {ep['protocol']})"
        if isinstance(ep, dict) and ep.get('base_url')
        else value
    )
    fingerprint = (
        ep.get('fingerprint')
        if isinstance(ep, dict) and ep.get('fingerprint') is not None
        else (
            (ep.get('base_url', ''), ep.get('model', ''), ep.get('protocol', ''), ep.get('auth_mode', ''))
            if isinstance(ep, dict)
            else (value,)
        )
    )
    core.deck.open_onboard_check_form(summary, fingerprint=fingerprint, endpoint_spec=ep)
    return 'next_step'


def _submit_onboard_check_step(core, form, value: str) -> str:
    configured = core._configured_roots_for_form()
    default_roots = shlex.join(configured) if configured else ''
    if value.lower() in ('s', 'skip'):
        core.deck.open_onboard_scope_form(default_roots, verification_state='unverified')
        return 'next_step'
    meta = form.metadata or {}
    if meta.get('probed') and meta.get('ok'):
        core.deck.open_onboard_scope_form(default_roots, verification_state='verified')
        return 'next_step'
    probe_fn = getattr(core.controller, 'probe_onboard_connectivity', None)
    if callable(probe_fn):
        res = probe_fn()
        ok = bool(res.get('ok'))
        form.metadata = {
            **meta,
            'probed': True,
            'ok': ok,
            'verification_state': 'verified' if ok else 'failed',
        }
        if ok:
            form.error = ''
            form.status_line = str(res.get('message') or '')
            core.deck.open_onboard_scope_form(default_roots, verification_state='verified')
            return 'next_step'
        form.status_line = ''
        form.error = str(res.get('message') or tr('端点推理实测未通过', 'Model streaming probe failed'))
        return 'error'
    core.deck.open_onboard_scope_form(default_roots, verification_state='unverified')
    return 'next_step'


def submit_inline_form(core, text: str) -> str:
    form = core.deck.form
    if form is None:
        return 'no_form'
    validation_err = validate_inline_form(form, text)
    if validation_err:
        form.error = validation_err
        return 'validation_error'
    value = text.strip()
    try:
        if form.kind == 'authorize_path':
            core.controller.save_configuration_roots(value, action_metadata=form.metadata)
        elif form.kind == 'external_input':
            meta = form.metadata or {}
            core.controller.fulfill_external_input(meta['work_order_id'], meta['request_id'], value)
        elif form.kind == 'goal_input':
            core.controller.goal(value)
        elif form.kind == 'onboard_model':
            return _submit_onboard_model_step(core, value)
        elif form.kind == 'onboard_check':
            return _submit_onboard_check_step(core, form, value)
        elif form.kind == 'onboard_scope':
            vstate = str((form.metadata or {}).get('verification_state') or 'unverified')
            if supports_kwarg(core.controller.save_onboard_scope, 'verification_state'):
                core.controller.save_onboard_scope(value, verification_state=vstate)
            else:
                core.controller.save_onboard_scope(value)
    except Exception as error:
        form.error = str(error)
        return 'error'
    core.deck.form = None
    core.deck.focused = False
    return 'submitted'
