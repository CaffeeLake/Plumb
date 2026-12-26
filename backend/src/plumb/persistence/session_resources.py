"""Use the same resource ownership rules for failure snapshots and cleanup checks."""


def belongs_to_session(collection, row, session_id):
    return row.get('session_id') == session_id or (
        collection == 'application_resources' and row.get('owner_session_id') == session_id
    )


def pending_session_resources(repo, task_id, session_id, *, include_applications=True):
    """None means there is no snapshot. An empty snapshot rules out a tracked resource fault."""
    list_rows = getattr(repo, 'list_collection', None)
    if not callable(list_rows):
        return None
    pending = {}
    collections = ('lab_operations', 'application_resources') if include_applications else ('lab_operations',)
    for collection in collections:
        rows = list_rows(collection, task_id=task_id)
        if not isinstance(rows, (list, tuple)):
            return None
        for key, row, _ in rows:
            if row.get('cleanup_confirmed') is not True and belongs_to_session(collection, row, session_id):
                pending[f'{collection}:{key}'] = row
    return pending
