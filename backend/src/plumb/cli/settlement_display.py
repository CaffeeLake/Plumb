"""Present task completion independently of receipts, chat history and cleanup."""

from plumb.cli.i18n import tr
from plumb.contracts.card_copy import translate_system_text


def current_member_snapshot(state, members):
    # /continue returns the terminal task before the member list refreshes. Keep the
    # controller's prior records available for history, but omit them from the live HUD.
    return () if state.get('settlement_reconciled') else members


def _receipts(state):
    for row in (state.get('scheduler') or {}).get('requests', ()):
        if not row.get('task_id') or row['task_id'] == state.get('task_id'):
            yield row


def has_unsettled_receipts(state):
    # A reconciliation response lists the records it saved, not all outstanding records.
    return state.get('status') in ('completed', 'budget_exhausted') and any(
        row.get('settled') is not True and row.get('status') in ('running', 'pausing', 'cancelling')
        for row in _receipts(state)
    )


def _current_owner(controller):
    conversation = getattr(controller, 'conversation', None) or {}
    return getattr(controller, 'task_id', None), conversation.get('conversation_id')


def owns_summary(controller, ctx):
    return (ctx['task_id'], ctx['conversation_id']) == _current_owner(controller)


def summary_pending(controller):
    ctx = getattr(controller, '_pending_run_finish', None)
    return ctx is not None and owns_summary(controller, ctx)


def summary_failed(controller):
    # The one-shot exit code still needs the original error, even after switching chats.
    return bool(getattr(controller, 'summary_persist_error', None)) and (
        getattr(controller, '_summary_error_owner', None) == _current_owner(controller)
    )


def with_dispatch_errors(controller, notice):
    # After reopening a conversation, unrelated failed attempts remain in the task history.
    # Only describe the current invocation and those explicitly reconciled by this action.
    state = controller.state
    ids = set(state.get('reconciled_invocations') or ())
    failures = {}
    if controller.run_owner_gen == controller._conversation_generation and controller.run_task_id == controller.task_id:
        if controller.run_dispatch_error:
            failures[controller.run_invocation_id] = controller.run_dispatch_error
        if controller.run_invocation_id:
            ids.add(controller.run_invocation_id)
    for row in _receipts(state):
        identifier = row.get('invocation_id')
        if identifier in ids and row.get('error'):
            failures.setdefault(identifier, row['error'])
    lines = [notice]
    for identifier, reason in failures.items():
        label = tr('执行失败', 'Execution failed')
        prefix = f'{label} ({identifier})' if identifier else label
        lines.append(f'{prefix} · {translate_system_text(reason)}')
    return '\n'.join(lines)


def cleanup_state(state):
    pending = state.get('cleanup_pending')
    cleanup = (state.get('settlement') or {}).get('cleanup') or {}
    owned = isinstance(pending, dict) and pending.get('blocked', True) and not pending.get('dependency_only')
    if owned or cleanup.get('status') == 'unconfirmed' or cleanup.get('cleanup_confirmed') is False:
        return 'unconfirmed'
    if cleanup.get('status') == 'confirmed':
        return 'confirmed'
    if pending and pending.get('blocked') and pending.get('dependency_only'):
        return 'dependency'
    return 'unknown'


def continued_task_notice(controller):
    state = controller.state
    if state.get('status') == 'completed':
        text = tr('本轮研究已结束，本次未重新调度。', 'Research ended. No new run was started.')
    else:
        text = tr(
            f'已核对收尾回执，当前任务状态为 {state.get("status")}。',
            f'Checked final receipts. Task status is {state.get("status")}.',
        )
    lines = [with_dispatch_errors(controller, text)]
    # The control response precedes the next agent snapshot. Only its own receipts are current.
    if has_unsettled_receipts(state):
        lines.append(tr('仍有收尾回执待确认。', 'Some final receipts are still pending.'))
    if summary_pending(controller):
        lines.append(tr('运行摘要仍待保存。', 'The run summary is still being saved.'))
    cleanup = cleanup_state(state)
    if cleanup == 'unconfirmed':
        lines.append(tr('清理尚未确认。', 'Cleanup is not confirmed.'))
    elif cleanup == 'dependency':
        lines.append(tr('同节点其他任务的清理仍待确认。', 'Another task on this node is awaiting cleanup confirmation.'))
    elif cleanup == 'unknown':
        lines.append(tr('清理状态未知。', 'Cleanup status is unknown.'))
    return '\n'.join(lines)
