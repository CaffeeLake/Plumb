"""Read and acknowledge user input at the execution boundary without service imports."""

MESSAGES = 'conversation_messages'


def pending_messages(store, task_id, agent_id=None):
    """An addressed message never becomes another agent's implicit shared context."""
    rows = [body for _identifier, body, _revision in store._repo.list_collection(
                MESSAGES, task_id=task_id, status='queued')
            if body['role'] == 'user' and body['agent_id'] in (None, agent_id)
            and body.get('audience') != 'lead']
    return sorted(rows, key=lambda row: int(row['message_id'].rsplit('-', 1)[1]))


def deliver_messages(store, message_ids, session_id):
    """Call after dispatching the input, never merely after saving a message."""
    ids = tuple(dict.fromkeys(mid for mid in (message_ids or ()) if mid))
    if not ids:
        return
    repo = getattr(store, '_repo', None)
    in_tx = callable(getattr(repo, '_active_transaction', None)) and repo._active_transaction() is not None
    if not in_tx and callable(getattr(repo, 'load', None)):
        needs_write = False
        for identifier in ids:
            loaded = repo.load(MESSAGES, identifier)
            if not (isinstance(loaded, tuple) and len(loaded) == 2 and isinstance(loaded[0], dict)):
                needs_write = True
                break
            if loaded[0].get('status') == 'queued':
                needs_write = True
                break
        if not needs_write:
            return
    with store.transaction(label='messages.deliver') as transaction:
        for identifier in ids:
            loaded = transaction._repo.load(MESSAGES, identifier)
            if loaded is None:
                continue
            body, revision = loaded
            if body['status'] == 'queued':
                transaction._repo.save(MESSAGES, identifier, {
                    **body, 'status': 'delivered', 'session_id': session_id,
                }, revision)


def cancel_messages(store, task_id):
    """Use the caller's stop transaction so revoked input cannot remain deliverable."""
    for identifier, body, revision in store._repo.list_collection(
            MESSAGES, task_id=task_id, status='queued'):
        if body['role'] == 'user':
            # Stop revokes research advice, not the user's independent pending question.
            store._repo.save(MESSAGES, identifier, {
                **body, 'status': 'cancelled',
                'reason': 'Task authorization was explicitly stopped before this input was delivered.',
            }, revision)
