"""Shared provider backpressure persistence, independent of kernel/workflow layers."""

from datetime import datetime
import os
from pathlib import Path
import threading

COLLECTION = 'provider_cooldowns'
RECOVERY_SPACING_S = 5
RECOVERY_WINDOW_S = 60
DEFAULT_QUOTA_PROBE_WINDOW_S = 1800.0
_ACTIVE_DIALOGUE_STATUSES = frozenset({'running', 'cleanup_pending'})
_RUNNING_STATUS = 'running'

_WS_PROVIDER_CACHE_LOCK = threading.Lock()
_WS_PROVIDER_CACHE: dict[Path, tuple[tuple[int, ...], str | None, dict[str, int | None]]] = {}


def workspace_provider_settings(repo) -> tuple[str | None, dict[str, int | None]]:
    """Keep the provider name and its limits from one file revision, without caching secrets."""
    repo_path = getattr(repo, 'path', None) or getattr(getattr(repo, '_parent_repo', None), 'path', None)
    if not repo_path:
        return None, {}
    parent = Path(repo_path).parent
    folders = (parent.parent, parent) if parent.name == '.plumb' else (parent,)
    for folder in folders:
        for name in ('plumb.json', 'providers.json'):
            path = folder / name
            try:
                st = path.stat()
            except OSError:
                continue
            return _provider_settings_at(path, (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size))
    return None, {}


def _provider_settings_at(path, revision):
    with _WS_PROVIDER_CACHE_LOCK:
        cached = _WS_PROVIDER_CACHE.get(path)
    if cached is not None and cached[0] == revision:
        return cached[1], cached[2]

    from plumb.provider_config import ProviderConfigError
    from plumb.runtime_config import RuntimeConfigError, load_runtime_config

    try:
        config = load_runtime_config(path.parent, environ={})
    except (RuntimeConfigError, ProviderConfigError):
        return None, {}
    # An empty models section explicitly selects the runtime default. A missing file has no selection.
    provider = (config.scheduling_policy().provider_id.strip() or 'default') if config.source else None
    if config.source == 'providers.json' and provider == 'official':
        provider = 'default'
    # An omitted limit on a configured provider inherits the global policy. Unknown IDs do not.
    limits = {name: spec.get('max_inflight') for name, spec in config.models.get('providers', {}).items()}
    with _WS_PROVIDER_CACHE_LOCK:
        _WS_PROVIDER_CACHE[path] = (revision, provider, limits)
    return provider, limits


def _read_workspace_configured_provider(repo) -> str | None:
    return workspace_provider_settings(repo)[0]


def record_cooldown(store, provider_id, now, delay, session_id):
    prior = store._repo.load(COLLECTION, provider_id)
    previous = prior[0] if prior else {}
    until = max(now + delay, previous.get('cooldown_until', 0))
    body = {**previous, 'provider_id': provider_id, 'cooldown_until': until,
            'pace_until': max(until + RECOVERY_WINDOW_S, previous.get('pace_until', 0)),
            'next_admission_at': max(until, previous.get('next_admission_at', 0)),
            'failure_session_id': session_id, 'updated_at': now}
    if delay:
        body['last_limit_at'] = now
        body['clean_success_streak'] = 0
        if 'adaptive_capacity' not in previous or now >= previous.get('cooldown_until', 0):
            body.update(_reduce_capacity(store, provider_id, previous, now))
    store._repo.save(COLLECTION, provider_id, body, prior[1] if prior else 0)
    return until


def record_quota_exhaustion(
    store,
    provider_id,
    *,
    now,
    until,
    reason,
    source_task_id=None,
    source_session_id=None,
):
    """Persist a provider-wide daily/account quota circuit-breaker."""
    prior = store._repo.load(COLLECTION, provider_id)
    previous = prior[0] if prior else {}
    target_until = (
        float(until) if until is not None else float(now) + DEFAULT_QUOTA_PROBE_WINDOW_S
    )
    prev_until = float(previous.get('quota_exhausted_until') or 0)
    effective_until = max(target_until, prev_until) if prev_until > float(now) else target_until
    body = {
        'cooldown_until': 0,
        'pace_until': 0,
        'next_admission_at': 0,
        **previous,
        'provider_id': provider_id,
        'quota_exhausted_until': effective_until,
        'quota_reason': str(reason or ''),
        'quota_recorded_at': float(now),
        'quota_source_task_id': str(source_task_id or ''),
        'quota_source_session_id': str(source_session_id or ''),
        'updated_at': float(now),
    }
    store._repo.save(COLLECTION, provider_id, body, prior[1] if prior else 0)
    return effective_until


def quota_circuit_status(store, provider_id, now) -> dict | None:
    """Return active quota circuit-breaker metadata when ``until > now``, else ``None``."""
    stored = store._repo.load(COLLECTION, provider_id)
    if stored is None:
        return None
    state = stored[0]
    until = state.get('quota_exhausted_until')
    if not isinstance(until, (int, float)) or until <= now:
        return None
    return {
        'provider_id': provider_id,
        'quota_exhausted_until': float(until),
        'quota_reason': str(state.get('quota_reason') or ''),
        'recorded_at': state.get('quota_recorded_at'),
        'source_task_id': str(state.get('quota_source_task_id') or ''),
        'source_session_id': str(state.get('quota_source_session_id') or ''),
        'remaining_s': max(0.0, float(until) - float(now)),
    }


_UNSET = object()


def capture_repo_provider_baseline(repo) -> None:
    """Snapshot startup workspace & environment provider config on ``repo`` without SQLite queries."""
    if repo is None:
        return
    repo._startup_ws_provider = _read_workspace_configured_provider(repo)
    repo._startup_env_provider = (os.environ.get('PLUMB_CODEX_PROVIDER') or '').strip()


def _task_quota_pause_anchor(store, repo, task_id: str) -> dict:
    """Extract the provider and configuration snapshot from the task's latest quota pause/fault."""
    anchor: dict = {
        'provider_id': None,
        'configured_provider_id': None,
        'env_provider_id': None,
        'workspace_provider_id': None,
        'at': None,
        'session_id': None,
    }
    q_events = ()
    list_events = getattr(store, 'list_events', None)
    if callable(list_events):
        from plumb.contracts.callable_compat import supports_kwarg

        if supports_kwarg(list_events, 'kinds'):
            q_events = list_events(task_id, kinds=('provider_quota_paused',))
        else:
            q_events = [e for e in list_events(task_id) if isinstance(e, dict) and e.get('kind') == 'provider_quota_paused']

    list_fn = getattr(repo, 'list_collection', None)
    cooldown_rows = list_fn(COLLECTION) if callable(list_fn) else ()
    has_any_quota_signal = bool(q_events) or any(
        isinstance(body, dict)
        and (
            body.get('quota_recorded_at')
            or body.get('quota_exhausted_until')
            or body.get('quota_source_task_id')
        )
        for _pid, body, _rev in (cooldown_rows or ())
    )

    # Redline-6 scan-budget fast path: skip decoding task decisions when zero quota pause signals exist.
    list_decisions = getattr(store, 'list_decisions', None)
    decisions = list_decisions(task_id) if (has_any_quota_signal and callable(list_decisions)) else ()
    if not decisions and not has_any_quota_signal and callable(list_decisions) and not callable(list_events):
        decisions = list_decisions(task_id)
    paused_rows = [
        (idx, row)
        for idx, row in enumerate(decisions or ())
        if isinstance(row, dict) and row.get('disposition') == 'paused'
    ]
    if paused_rows:
        _idx, latest_pause = max(
            paused_rows,
            key=lambda item: (
                float(item[1]['created_at']) if isinstance(item[1].get('created_at'), (int, float)) else -1.0,
                item[0],
            ),
        )
        if latest_pause.get('source') == 'provider_quota_exhausted':
            if latest_pause.get('provider_id'):
                anchor['provider_id'] = str(latest_pause['provider_id']).strip() or None
            if 'configured_provider_id' in latest_pause:
                anchor['configured_provider_id'] = str(latest_pause.get('configured_provider_id') or '').strip()
            if 'env_provider_id' in latest_pause:
                anchor['env_provider_id'] = str(latest_pause.get('env_provider_id') or '').strip()
            if 'workspace_provider_id' in latest_pause:
                anchor['workspace_provider_id'] = str(latest_pause.get('workspace_provider_id') or '').strip()
            if isinstance(latest_pause.get('created_at'), (int, float)):
                anchor['at'] = float(latest_pause['created_at'])
            if latest_pause.get('session_id'):
                anchor['session_id'] = str(latest_pause['session_id']).strip() or None

    if q_events:
        ev = q_events[-1]
        if not anchor['provider_id'] and ev.get('provider_id'):
            anchor['provider_id'] = str(ev['provider_id']).strip() or None
        if anchor['configured_provider_id'] is None and 'configured_provider_id' in ev:
            anchor['configured_provider_id'] = str(ev.get('configured_provider_id') or '').strip()
        if anchor['env_provider_id'] is None and 'env_provider_id' in ev:
            anchor['env_provider_id'] = str(ev.get('env_provider_id') or '').strip()
        if anchor['workspace_provider_id'] is None and 'workspace_provider_id' in ev:
            anchor['workspace_provider_id'] = str(ev.get('workspace_provider_id') or '').strip()
        if anchor['at'] is None and isinstance(ev.get('recorded_at'), (int, float)):
            anchor['at'] = float(ev['recorded_at'])
        if not anchor['session_id'] and ev.get('source_session_id'):
            anchor['session_id'] = str(ev['source_session_id']).strip() or None

    load_fn = getattr(repo, 'load', None)
    if not anchor['provider_id'] and anchor['session_id'] and callable(load_fn):
        f_row = load_fn('runtime_failures', anchor['session_id'])
        if isinstance(f_row, tuple) and isinstance(f_row[0], dict) and f_row[0].get('provider_id'):
            anchor['provider_id'] = str(f_row[0]['provider_id']).strip() or None
            if anchor['at'] is None and isinstance(f_row[0].get('created_at'), (int, float)):
                anchor['at'] = float(f_row[0]['created_at'])

    if not anchor['provider_id'] and cooldown_rows:
        best_at = -1.0
        for pid, body, _rev in cooldown_rows:
            if not isinstance(body, dict):
                continue
            if str(body.get('quota_source_task_id') or '') != task_id:
                continue
            rec_at = body.get('quota_recorded_at')
            rec_ts = float(rec_at) if isinstance(rec_at, (int, float)) else 0.0
            if rec_ts >= best_at:
                best_at = rec_ts
                anchor['provider_id'] = str(pid).strip() or None
                if anchor['at'] is None and rec_ts > 0.0:
                    anchor['at'] = rec_ts
    return anchor


def task_has_explicit_provider_context(
    store, task_id: str | None, *, configured_provider_id: str | None = None,
) -> bool:
    """Return True when ``task_id`` has any recorded or configured provider identity beyond bare default."""
    if configured_provider_id and str(configured_provider_id).strip() not in ('', 'default'):
        return True
    if (os.environ.get('PLUMB_CODEX_PROVIDER') or '').strip():
        return True
    repo = getattr(store, '_repo', None)
    if repo is None or not task_id:
        return False
    if (getattr(repo, '_startup_ws_provider', None) or getattr(repo, '_startup_env_provider', None)
            or _read_workspace_configured_provider(repo)):
        return True
    load_fn = getattr(repo, 'load', None)
    if callable(load_fn):
        demand = load_fn('scheduling_demands', task_id)
        if isinstance(demand, tuple) and len(demand) == 2 and isinstance(demand[0], dict):
            if str(demand[0].get('provider_id') or '').strip():
                return True
    anchor = _task_quota_pause_anchor(store, repo, task_id)
    return bool(anchor.get('provider_id') or anchor.get('configured_provider_id'))


def resolve_task_provider_id(
    store,
    task_id: str | None,
    *,
    default_provider_id: str = 'default',
    configured_provider_id: str | None = None,
    fault_provider_id: str | None = None,
    workspace_provider_id=_UNSET,
    baseline_workspace_provider_id=_UNSET,
    baseline_env_provider_id=_UNSET,
) -> str:
    """Resolve the single effective provider ID for ``task_id`` without cross-task or stale-provider bleed."""
    explicit_cfg = str(configured_provider_id).strip() if configured_provider_id is not None else ''
    cfg_pid = explicit_cfg or str(default_provider_id or 'default').strip() or 'default'
    env_pid = (os.environ.get('PLUMB_CODEX_PROVIDER') or '').strip()
    fault_override = str(fault_provider_id).strip() if fault_provider_id else ''
    repo = getattr(store, '_repo', None)
    if repo is None:
        return env_pid or fault_override or cfg_pid

    root_repo = getattr(repo, '_parent_repo', None) or repo
    ws_pid = (_read_workspace_configured_provider(root_repo)
              if workspace_provider_id is _UNSET else workspace_provider_id)

    base_ws = (
        getattr(root_repo, '_startup_ws_provider', _UNSET)
        if baseline_workspace_provider_id is _UNSET
        else baseline_workspace_provider_id
    )
    base_env = (
        getattr(root_repo, '_startup_env_provider', _UNSET)
        if baseline_env_provider_id is _UNSET
        else baseline_env_provider_id
    )
    ws_changed = (base_ws is not _UNSET) and ((ws_pid or '') != (base_ws or ''))
    env_changed = (base_env is not _UNSET) and (env_pid != (base_env or ''))

    # apply_model_config exported the startup selection. Its unchanged copy is not a live override.
    if ws_changed and base_ws and base_ws == base_env and env_pid in ('', base_env):
        return ws_pid or 'default'
    if ws_pid == 'official' and env_pid:
        ws_pid = env_pid

    if not task_id:
        if env_changed:
            return env_pid or (ws_pid if (ws_changed or explicit_cfg in ('', 'default')) else None) or explicit_cfg or ws_pid or 'default'
        if env_pid and (explicit_cfg in ('', 'default', env_pid) or base_env is _UNSET):
            return env_pid
        if ws_changed:
            return ws_pid or env_pid or (explicit_cfg if explicit_cfg not in ('', base_ws or '') else '') or 'default'
        if fault_override:
            return fault_override
        if explicit_cfg not in ('', 'default'):
            return explicit_cfg
        return ws_pid or cfg_pid

    demand_pid = ''
    demand_at: float | None = None
    load_fn = getattr(repo, 'load', None)
    if callable(load_fn):
        demand = load_fn('scheduling_demands', task_id)
        if isinstance(demand, tuple) and len(demand) == 2 and isinstance(demand[0], dict):
            demand_pid = str(demand[0].get('provider_id') or '').strip()
            raw_at = demand[0].get('updated_at')
            if isinstance(raw_at, (int, float)) and not isinstance(raw_at, bool):
                demand_at = float(raw_at)

    anchor = _task_quota_pause_anchor(store, repo, task_id)
    fault_pid = anchor['provider_id'] or (fault_override or None)
    anchor_at = anchor['at']
    anchor_cfg = anchor['configured_provider_id']
    anchor_env = anchor['env_provider_id']
    anchor_ws = anchor['workspace_provider_id']

    # 1. Explicit post-pause scheduling_demands update wins unless live env/workspace subsequently changed.
    if (
        demand_pid
        and not env_changed
        and not ws_changed
        and anchor_at is not None
        and demand_at is not None
        and demand_at > anchor_at
        and demand_pid != fault_pid
    ):
        return demand_pid

    # 2. Live PLUMB_CODEX_PROVIDER switch since pause or service startup.
    if anchor_env is not None and env_pid != anchor_env:
        if env_pid:
            return env_pid
        return (ws_pid if (ws_changed or explicit_cfg in ('', 'default')) else None) or (explicit_cfg or ws_pid or 'default')
    if env_changed:
        if env_pid:
            return env_pid
        return (ws_pid if (ws_changed or explicit_cfg in ('', 'default')) else None) or (explicit_cfg or ws_pid or 'default')
    if env_pid and explicit_cfg in ('', 'default', env_pid):
        if (fault_pid and env_pid != fault_pid) or not demand_pid:
            return env_pid

    # 3. Live workspace plumb.json / providers.json switch since pause or service startup (including '' -> 'provider-d').
    if anchor_ws is not None:
        if (ws_pid or '') != anchor_ws:
            if ws_pid:
                return ws_pid
            return env_pid or (explicit_cfg if explicit_cfg != (base_ws or '') else '') or 'default'
    else:
        if ws_changed:
            if ws_pid:
                return ws_pid
            return env_pid or (explicit_cfg if explicit_cfg != (base_ws or '') else '') or 'default'
        if ws_pid and fault_pid and ws_pid != fault_pid and explicit_cfg in ('', 'default', fault_pid):
            return ws_pid

    # 4. Authoritative configured SchedulingPolicy provider on the owning KernelLoop/PlumbService.
    if explicit_cfg and anchor_cfg is not None and anchor_cfg != '' and explicit_cfg != anchor_cfg:
        return explicit_cfg
    if explicit_cfg not in ('', 'default'):
        if fault_pid and anchor_cfg == explicit_cfg:
            return fault_pid
        return explicit_cfg
    if explicit_cfg == 'default' and ws_pid == 'default':
        return 'default'

    # 5. Store-only / default-configured callers: honor recorded task demand or fault anchor.
    if demand_pid:
        if fault_pid and demand_pid != fault_pid:
            if anchor_cfg is not None and demand_pid == anchor_cfg and (
                anchor_at is None or demand_at is None or demand_at <= anchor_at
            ):
                return fault_pid
            return demand_pid
        return demand_pid

    if fault_pid:
        return fault_pid
    if ws_pid:
        return ws_pid
    return cfg_pid


def effective_service_provider_id(service, task_id: str | None = None) -> str:
    """Resolve effective provider ID on a service instance with safe fallback."""
    eff_fn = getattr(service, 'effective_provider_id', None)
    if callable(eff_fn):
        return eff_fn(task_id)
    kernel = getattr(service, '_kernel', None)
    return getattr(getattr(kernel, 'scheduling', None), 'provider_id', None) or 'default'


def active_task_quota_circuit(
    store,
    task_id: str | None,
    now: float,
    *,
    default_provider_id: str = 'default',
    configured_provider_id: str | None = None,
) -> dict | None:
    """Resolve the active quota circuit blocking ``task_id`` on its single effective provider."""
    repo = getattr(store, '_repo', None)
    if repo is None:
        return None
    resolved_pid = resolve_task_provider_id(
        store,
        task_id,
        default_provider_id=default_provider_id or 'default',
        configured_provider_id=configured_provider_id,
    )
    return quota_circuit_status(store, resolved_pid, now)


def has_quota_circuit(store, provider_id) -> bool:
    """Cheap read-only check whether ``provider_id`` retains any persisted quota circuit fields."""
    if not hasattr(store, '_repo'):
        return False
    stored = store._repo.load(COLLECTION, provider_id)
    if stored is None:
        return False
    state = stored[0]
    return bool(
        state.get('quota_exhausted_until')
        or state.get('quota_reason')
        or state.get('quota_recorded_at')
        or state.get('quota_source_task_id')
        or state.get('quota_source_session_id')
    )


def clear_quota_circuit(store, provider_id) -> bool:
    """Clear any persisted quota circuit-breaker (on explicit operator action or live model success)."""
    if not hasattr(store, '_repo'):
        return False
    stored = store._repo.load(COLLECTION, provider_id)
    if stored is None:
        return False
    state, revision = stored
    if not (
        state.get('quota_exhausted_until')
        or state.get('quota_reason')
        or state.get('quota_recorded_at')
        or state.get('quota_source_task_id')
        or state.get('quota_source_session_id')
    ):
        return False
    store._repo.save(
        COLLECTION,
        provider_id,
        {
            **state,
            'quota_exhausted_until': 0,
            'quota_reason': '',
            'quota_recorded_at': 0,
            'quota_source_task_id': '',
            'quota_source_session_id': '',
        },
        revision,
    )
    return True


def _format_timestamp(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M:%S')
    except (OverflowError, OSError, TypeError, ValueError):
        try:
            return f'{float(ts):.0f}'
        except (TypeError, ValueError):
            return str(ts)


def admission_reason(store, provider_id, now):
    if circuit := quota_circuit_status(store, provider_id, now):
        detail = f"（{circuit['quota_reason'][:160]}）" if circuit['quota_reason'] else ''
        reset_str = _format_timestamp(circuit['quota_exhausted_until'])
        return (
            f"模型服务商 {provider_id} 配额已耗尽，熔断至 {reset_str} 后继续{detail}。"
        )
    stored = store._repo.load(COLLECTION, provider_id)
    if stored is None:
        return None
    state = stored[0]
    if state.get('cooldown_until', 0) > now:
        cooldown_str = _format_timestamp(state['cooldown_until'])
        return f"模型服务商 {provider_id} 限流，冷却至 {cooldown_str} 后继续。"
    if state.get('pace_until', 0) > now and state.get('next_admission_at', 0) > now:
        return '模型服务商限流恢复中，等待错峰启动。' if not provider_id else f'模型服务商 {provider_id} 限流恢复中，等待错峰启动。'
    return None


def record_admission(store, provider_id, now, *, capacity=None):
    stored = store._repo.load(COLLECTION, provider_id)
    if stored is None and capacity is None:
        return
    state, revision = stored if stored else ({'provider_id': provider_id, 'cooldown_until': 0,
                                             'pace_until': 0, 'next_admission_at': 0}, 0)
    state = {**state, 'admitted_peak': max(state.get('admitted_peak', 0),
                                          _inflight_count(store, provider_id))}
    if capacity is not None:
        if state.get('configured_capacity') not in (None, capacity):
            # A switch is not evidence that the provider recovered from its last rate limit.
            if state.get('adaptive_capacity', capacity) >= capacity:
                state.pop('adaptive_capacity', None)
            state.pop('clean_success_streak', None)
        state['configured_capacity'] = capacity
    if state.get('pace_until', 0) > now:
        state['next_admission_at'] = now + RECOVERY_SPACING_S
    store._repo.save(COLLECTION, provider_id, state, revision)


def capacity_limit(store, policy):
    ceiling = min(policy.max_inflight, policy.provider_max_inflight or policy.max_inflight)
    stored = store._repo.load(COLLECTION, policy.provider_id)
    return min(ceiling, stored[0].get('adaptive_capacity', ceiling)) if stored else ceiling


def _inflight_count(store, provider_id):
    active_dialogues = [
        body for _, body, _ in store._repo.list_collection('dialogue_runtimes')
        if body.get('status') in _ACTIVE_DIALOGUE_STATUSES
    ]
    return (sum(row.record.provider_id in (provider_id, 'default', 'unknown')
                for row in store.list_inflight_sessions())
            + sum(row.get('provider_id') in (provider_id, 'default', 'unknown') for row in active_dialogues))


def _reduce_capacity(store, provider_id, previous, now):
    reference = previous.get('adaptive_capacity') or previous.get('admitted_peak')
    reference = reference or previous.get('configured_capacity') or max(1, _inflight_count(store, provider_id))
    reference = min(reference, previous.get('configured_capacity', reference))
    return {'adaptive_capacity': max(1, reference // 2), 'wave_capacity': reference,
            'wave_started_at': now}


def record_success(store, session, now):
    """Called only after a valid accepted result, not just a normally terminated model turn."""
    if (session.status != _RUNNING_STATUS
            or store.load_task(session.task_id).record.status != _RUNNING_STATUS):
        return
    stored = store._repo.load(COLLECTION, session.provider_id)
    if not stored:
        return
    state, revision = stored
    updated = dict(state)
    changed = False
    if (
        updated.get('quota_exhausted_until')
        or updated.get('quota_reason')
        or updated.get('quota_recorded_at')
        or updated.get('quota_source_task_id')
        or updated.get('quota_source_session_id')
    ):
        updated['quota_exhausted_until'] = 0
        updated['quota_reason'] = ''
        updated['quota_recorded_at'] = 0
        updated['quota_source_task_id'] = ''
        updated['quota_source_session_id'] = ''
        changed = True
    if 'adaptive_capacity' in updated:
        streak = int(updated.get('clean_success_streak', 0) or 0) + 1
        updated['clean_success_streak'] = streak
        changed = True
        quiet_since = max(updated.get('last_limit_at', 0), updated.get('last_capacity_increase_at', 0))
        fast_window_s = RECOVERY_WINDOW_S / 3.0 if streak >= 3 else RECOVERY_WINDOW_S
        if now >= max(updated.get('cooldown_until', 0), quiet_since + fast_window_s):
            capacity = updated['adaptive_capacity']
            ceiling = updated.get('configured_capacity', capacity)
            if capacity < ceiling:
                step = 2 if (streak >= 4 and ceiling - capacity >= 4) else 1
                updated['adaptive_capacity'] = min(ceiling, capacity + step)
                updated['last_capacity_increase_at'] = now
                updated['clean_success_streak'] = 0
    if changed:
        store._repo.save(COLLECTION, session.provider_id, updated, revision)
