"""Bounded session-local script staging, execution, and artifact transfer for pure-local tasks.

Used strictly when an authorized task has no remote SSH/Docker lab node
(``grant.get('node') is None and grant.get('local_session_tools') is True``), so
``app-server`` structured experts (including ``NativeGoalRuntime`` + ``SubagentBridge``)
can execute knowledge packaging/checker scripts and batch-stage deliverables inside their
private ``session_dir`` without enabling unmediated host ``shell_tool``.
"""

from __future__ import annotations

import errno
import itertools
import json
import os
from pathlib import Path, PurePosixPath
import select
import signal
import stat
import subprocess
import sys
import time

from plumb.contracts.artifact_source import (
    MAX_ARTIFACT_BATCH_PLAN_BYTES,
    MAX_ARTIFACT_SOURCE_BYTES,
    validate_batch_source,
    validate_source,
)
from plumb.contracts.capability_stage import capability_stage_plan
from plumb.executor.codex_environment import executor_environment
from plumb.service.lab import (
    DEFAULT_LAB_EXECUTION_TIMEOUT_SECONDS,
    LabPreExecutionValidationError,
    _expand_session_cleanup_path,
    _validated_execution_timeout_seconds,
)

_MAX_OUTPUT_CAPTURE_BYTES = 262144
_LOCAL_CHILD_SEQ = itertools.count(1)


def is_local_session_grant(grant: dict | None) -> bool:
    return bool(
        isinstance(grant, dict)
        and not grant.get('node')
        and not grant.get('lab_observation')
        and grant.get('local_session_tools') is True
    )


def _assert_no_symlink_chain(base: Path, target_rel: PurePosixPath | str) -> Path:
    if os.path.islink(base):
        raise ValueError('Session directory must not be a symlink.')
    cur = base
    rel = PurePosixPath(target_rel) if not isinstance(target_rel, PurePosixPath) else target_rel
    for part in rel.parts:
        if part in ('', '.'):
            continue
        if part == '..':
            raise ValueError('Relative path must not traverse parent directories.')
        cur = cur / part
        if os.path.islink(cur):
            raise ValueError('Symlinks are forbidden inside session artifact directories.')
    return cur


def _resolve_session_subdir(session_root: Path, name: str) -> Path:
    """Resolve ``work``, ``out``, or ``tmp`` under ``session_root`` safely.

    ``prepare_session_workspace()`` creates ``work-{session_id}`` / ``out-{session_id}``
    alongside single-hop relative symlinks ``work -> work-{session_id}`` and
    ``out -> out-{session_id}``. Accept either a real directory ``session_root / name``
    or that exact canonical single-hop relative symlink, rejecting any other symlink.
    """
    if name not in ('work', 'out', 'tmp'):
        raise LabPreExecutionValidationError(f'Unsupported session subdirectory: {name}')
    if os.path.islink(session_root):
        raise LabPreExecutionValidationError('Session directory must not be a symlink.')
    entry = session_root / name
    if os.path.islink(entry):
        expected_rel = f'{name}-{session_root.name}'
        backing = session_root / expected_rel
        try:
            link_target = os.readlink(entry)
        except OSError as error:
            raise LabPreExecutionValidationError(f'Unreadable session {name} link: {error}') from error
        if link_target != expected_rel or os.path.islink(backing) or not backing.is_dir():
            raise LabPreExecutionValidationError(
                f'Session {name} symlink must point strictly to {expected_rel}.'
            )
        resolved = entry.resolve(strict=True)
        if resolved != backing:
            raise LabPreExecutionValidationError(f'Session {name} symlink resolved outside {expected_rel}.')
        return backing
    if entry.exists() and not entry.is_dir():
        raise LabPreExecutionValidationError(f'Session {name} path is not a directory.')
    entry.mkdir(parents=True, exist_ok=True)
    return entry.resolve(strict=True)


def _ensure_session_dirs(session_dir: Path) -> tuple[Path, Path, Path]:
    if os.path.islink(session_dir):
        raise LabPreExecutionValidationError('Session directory must not be a symlink.')
    session_root = session_dir.resolve(strict=True)
    return (
        _resolve_session_subdir(session_root, 'work'),
        _resolve_session_subdir(session_root, 'out'),
        _resolve_session_subdir(session_root, 'tmp'),
    )


def _resolve_authorized_local_cwd(host, request, raw_cwd: str | None) -> Path:
    if os.path.islink(request.session_dir):
        raise LabPreExecutionValidationError('Session directory must not be a symlink.')
    session_root = Path(request.session_dir).resolve(strict=True)
    work_dir, _out_dir, _tmp_dir = _ensure_session_dirs(session_root)
    if raw_cwd is None or not str(raw_cwd).strip():
        return work_dir
    raw_str = str(raw_cwd).strip()
    if '\x00' in raw_str:
        raise LabPreExecutionValidationError('cwd must not contain NUL bytes.')
    candidate = Path(raw_str)
    if not candidate.is_absolute():
        candidate = work_dir / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as error:
        raise LabPreExecutionValidationError(f'cwd does not exist: {raw_str}') from error
    except OSError as error:
        raise LabPreExecutionValidationError(f'cwd could not be resolved: {error}') from error
    if not resolved.is_dir():
        raise LabPreExecutionValidationError(f'cwd is not a directory: {raw_str}')

    allowed_roots = [session_root]
    for root in getattr(request, 'allowed_read_roots', ()) or ():
        try:
            allowed_roots.append(Path(root).resolve())
        except OSError:
            continue
    if not any(resolved == root or resolved.is_relative_to(root) for root in allowed_roots):
        raise LabPreExecutionValidationError(
            f'cwd {raw_str!r} is outside authorized local read_roots and this session workspace.'
        )

    denied_paths: list[Path] = []
    for dp in getattr(request, 'denied_read_paths', ()) or ():
        try:
            denied_paths.append(Path(dp).resolve())
        except OSError:
            continue
    config = getattr(host, 'config', None)
    if config is not None and callable(getattr(config, 'secret_paths', None)):
        for sp in config.secret_paths() or ():
            try:
                denied_paths.append(Path(sp).resolve())
            except OSError:
                continue
    if any(resolved == dp or resolved.is_relative_to(dp) for dp in denied_paths):
        raise LabPreExecutionValidationError('cwd points inside a protected host configuration/credential path.')
    return resolved


def _validate_local_cleanup_paths(
    cleanup_paths, session_root: Path,
) -> list[tuple[Path, PurePosixPath]] | None:
    if cleanup_paths is None:
        return None
    if not isinstance(cleanup_paths, (list, tuple)) or not all(
        isinstance(item, str) and item.strip() and '\x00' not in item for item in cleanup_paths
    ):
        raise LabPreExecutionValidationError(
            'cleanup_paths must be an array of nonempty path strings without NUL bytes.'
        )
    work_dir, out_dir, tmp_dir = _ensure_session_dirs(session_root)
    alias_map = (
        (session_root / 'work', work_dir),
        (session_root / 'out', out_dir),
        (session_root / 'tmp', tmp_dir),
    )
    allowed_bases = (work_dir, out_dir, tmp_dir)
    targets: list[tuple[Path, PurePosixPath]] = []
    for item in cleanup_paths:
        expanded = _expand_session_cleanup_path(item.strip(), str(session_root))
        p = Path(expanded)
        if not p.is_absolute():
            p = work_dir / p
        norm = Path(os.path.abspath(str(p)))
        for alias_root, real_base in alias_map:
            if norm != alias_root and norm.is_relative_to(alias_root):
                norm = real_base / norm.relative_to(alias_root)
                break
        matched_base = next(
            (base for base in allowed_bases if norm != base and norm.is_relative_to(base)),
            None,
        )
        if matched_base is None:
            raise LabPreExecutionValidationError(
                'Local session cleanup_paths must stay strictly inside session work/, out/, or tmp/.'
            )
        rel = PurePosixPath(norm.relative_to(matched_base).as_posix())
        if not rel.parts or any(part in ('', '.', '..') for part in rel.parts):
            raise LabPreExecutionValidationError('Invalid local session cleanup_paths entry.')
        targets.append((matched_base, rel))
    return targets


def _rmtree_no_symlink_follow(dir_path: Path) -> None:
    with os.scandir(dir_path) as it:
        for entry in it:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                os.unlink(entry.path)
            else:
                _rmtree_no_symlink_follow(Path(entry.path))
    os.rmdir(dir_path)


def _delete_cleanup_target(base: Path, rel: PurePosixPath) -> None:
    if os.path.islink(base):
        raise OSError('Cleanup base directory must not be a symlink.')
    parts = [p for p in rel.parts if p not in ('', '.')]
    if not parts or any(p == '..' for p in parts):
        raise OSError('Invalid cleanup relative path.')
    cur = base
    for parent_part in parts[:-1]:
        cur = cur / parent_part
        if os.path.islink(cur):
            raise OSError(f'Refusing to traverse symlink parent during cleanup: {cur}')
        if not cur.exists():
            return
    leaf = cur / parts[-1]
    try:
        st = os.lstat(leaf)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        os.unlink(leaf)
    else:
        _rmtree_no_symlink_follow(leaf)


def validate_local_run_args(host, request, args) -> None:
    if not isinstance(args, dict):
        raise LabPreExecutionValidationError('plumb_lab_run arguments must be an object.')
    command = args.get('command')
    if not isinstance(command, str) or not command.strip() or '\x00' in command:
        raise LabPreExecutionValidationError('Lab command must be nonempty text without NUL bytes.')
    if os.path.islink(request.session_dir):
        raise LabPreExecutionValidationError('Session directory must not be a symlink.')
    session_root = Path(request.session_dir).resolve(strict=True)
    _validate_local_cleanup_paths(args.get('cleanup_paths'), session_root)
    if args.get('cwd') is not None:
        _resolve_authorized_local_cwd(host, request, args.get('cwd'))
    timeout = args.get('execution_timeout_s', DEFAULT_LAB_EXECUTION_TIMEOUT_SECONDS)
    if timeout is not None:
        _validated_execution_timeout_seconds(timeout)


def local_stage_capability(request, snapshot_bytes: bytes, *, logical_path: str) -> dict:
    plan = capability_stage_plan(logical_path)
    if os.path.islink(request.session_dir):
        raise ValueError('Session directory must not be a symlink.')
    session_root = Path(request.session_dir).resolve(strict=True)
    work_dir, _out_dir, _tmp_dir = _ensure_session_dirs(session_root)
    dest = _assert_no_symlink_chain(work_dir, plan.destination_relative_path)
    parent_rel = PurePosixPath(plan.destination_relative_path).parent
    cur = work_dir
    for part in parent_rel.parts:
        if part in ('', '.'):
            continue
        cur = cur / part
        if os.path.islink(cur):
            raise ValueError('Symlinks are forbidden inside staged capability directories.')
        cur.mkdir(exist_ok=True)
    dest.write_bytes(snapshot_bytes)
    dest.chmod(0o700)
    return {
        'status': 'succeeded',
        'logical_path': plan.logical_path,
        'bytes': len(snapshot_bytes),
        'remote_path': str(dest),
        'files': [{'path': str(dest), 'bytes': len(snapshot_bytes)}],
        'staged': True,
        'cleanup_confirmed': True,
    }


def _reap_process_group(proc: subprocess.Popen) -> bool:
    pgid = proc.pid
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, OSError):
            pass
        if sig == signal.SIGTERM:
            term_deadline = time.monotonic() + 1.5
            while time.monotonic() < term_deadline and proc.poll() is None:
                time.sleep(0.03)
    try:
        proc.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        return False
    verify_deadline = time.monotonic() + 0.5
    while time.monotonic() < verify_deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.02)
    try:
        os.killpg(pgid, 0)
        return False
    except ProcessLookupError:
        return True
    except OSError as err:
        return err.errno == errno.ESRCH


def _spawn_local_process(request, shell_argv: list[str], *, cwd: Path, env: dict, timeout_s: float):
    lock_fd = getattr(request, 'resource_lock_fd', None)
    guarded = lock_fd is not None
    guard_path = Path(__file__).resolve().parents[1] / 'executor' / 'process_guard.py'
    argv = (
        [sys.executable, str(guard_path), str(lock_fd), *shell_argv]
        if guarded
        else shell_argv
    )
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE if guarded else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        pass_fds=(lock_fd,) if guarded else (),
    )
    if request.publish_runtime is not None:
        from plumb.persistence.session_runtime import _process_identity

        identity = _process_identity(proc.pid)
        seq = next(_LOCAL_CHILD_SEQ)
        request.publish_runtime({
            'phase': f'child-{proc.pid}-{seq}',
            'process_group': proc.pid,
            **({'process_identity': identity} if identity else {}),
        })
    if guarded and proc.stdin is not None:
        handshake = json.dumps({
            'parent_pid': os.getpid(),
            'timeout_s': timeout_s,
            'prompt': '',
        }).encode('utf-8')
        try:
            proc.stdin.write(handshake)
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
    return proc


def local_lab_run(
    host,
    request,
    args: dict,
    *,
    cancelled=None,
    on_output=None,
    execution_timeout_s: float = DEFAULT_LAB_EXECUTION_TIMEOUT_SECONDS,
) -> dict:
    validate_local_run_args(host, request, {**args, 'execution_timeout_s': execution_timeout_s})
    command = args['command']
    session_root = Path(request.session_dir).resolve(strict=True)
    work_dir, out_dir, tmp_dir = _ensure_session_dirs(session_root)
    cwd = _resolve_authorized_local_cwd(host, request, args.get('cwd'))
    cleanup_targets = _validate_local_cleanup_paths(args.get('cleanup_paths'), session_root) or []
    timeout_s = _validated_execution_timeout_seconds(execution_timeout_s)

    env = dict(executor_environment(getattr(request, 'secret_env_names', ())))
    env.update({
        'PLUMB_SESSION_ROOT': str(session_root),
        'PLUMB_SESSION_WORK': str(work_dir),
        'PLUMB_SESSION_OUT': str(out_dir),
        'TMPDIR': str(tmp_dir),
    })
    shell_bin = '/bin/bash' if Path('/bin/bash').is_file() else '/bin/sh'
    proc = _spawn_local_process(
        request, [shell_bin, '-c', command], cwd=cwd, env=env, timeout_s=timeout_s,
    )

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdout_truncated = False
    stderr_truncated = False
    timed_out = False
    was_cancelled = False
    cleanup_confirmed = True
    deadline = time.monotonic() + timeout_s

    fd_map = {}
    if proc.stdout is not None:
        os.set_blocking(proc.stdout.fileno(), False)
        fd_map[proc.stdout.fileno()] = ('stdout', proc.stdout)
    if proc.stderr is not None:
        os.set_blocking(proc.stderr.fileno(), False)
        fd_map[proc.stderr.fileno()] = ('stderr', proc.stderr)

    try:
        while fd_map or proc.poll() is None:
            if cancelled and cancelled():
                was_cancelled = True
                cleanup_confirmed = _reap_process_group(proc)
                break
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                cleanup_confirmed = _reap_process_group(proc)
                break
            if fd_map:
                wait_s = min(0.05, max(0.005, deadline - now))
                ready, _, _ = select.select(list(fd_map.keys()), [], [], wait_s)
                for fd in ready:
                    kind, _stream = fd_map[fd]
                    try:
                        chunk = os.read(fd, 16384)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        fd_map.pop(fd, None)
                        continue
                    buf = stdout_buf if kind == 'stdout' else stderr_buf
                    rem = _MAX_OUTPUT_CAPTURE_BYTES - len(buf)
                    if rem > 0:
                        buf.extend(chunk[:rem])
                    if len(chunk) > max(0, rem):
                        if kind == 'stdout':
                            stdout_truncated = True
                        else:
                            stderr_truncated = True
                    if callable(on_output):
                        on_output(kind, chunk.decode('utf-8', 'replace'))
            else:
                time.sleep(0.01)
            if proc.poll() is not None and not fd_map:
                break
        if not was_cancelled and not timed_out:
            proc.wait(timeout=1.0)
            cleanup_confirmed = _reap_process_group(proc)
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        for base, rel in cleanup_targets:
            try:
                _delete_cleanup_target(base, rel)
            except OSError:
                cleanup_confirmed = False

    stdout_text = stdout_buf.decode('utf-8', 'replace')
    stderr_text = stderr_buf.decode('utf-8', 'replace')
    if was_cancelled:
        return {
            'status': 'cancelled',
            'exit_code': proc.returncode,
            'stdout': stdout_text,
            'stderr': stderr_text,
            'error': 'Local session command cancelled.',
            'cleanup_confirmed': cleanup_confirmed,
        }
    if timed_out:
        return {
            'status': 'failed',
            'timed_out': True,
            'exit_code': proc.returncode,
            'stdout': stdout_text,
            'stderr': stderr_text,
            'error': f'Local session command timed out after {timeout_s:g}s.',
            'cleanup_confirmed': cleanup_confirmed,
        }
    exit_code = proc.returncode if proc.returncode is not None else -1
    result = {
        'status': 'succeeded' if exit_code == 0 else 'failed',
        'exit_code': exit_code,
        'stdout': stdout_text,
        'stderr': stderr_text,
        'cleanup_confirmed': cleanup_confirmed,
    }
    if stdout_truncated or stderr_truncated:
        result['output_truncated'] = True
    if exit_code != 0:
        result['error'] = f'Command exited with status {exit_code}.'
    return result


def _resolve_local_artifact_source(host, request, source_ref: str, rel_path: str) -> Path:
    current = host._session(request)
    is_substantive = False
    if current.repair_of_session_id:
        loaded_fmt = host.store._repo.load('delivery_formats', current.logical_delivery_id)
        is_substantive = bool(
            loaded_fmt
            and isinstance(loaded_fmt[0], dict)
            and loaded_fmt[0].get('mode') == 'substantive_finalization'
        )
    if (
        current.task_id != request.task_id
        or current.status != 'running'
        or current.role != 'expert'
        or (current.repair_of_session_id and not is_substantive)
    ):
        raise ValueError('Artifact reception requires an active author session of this task.')
    source_row = host.store.load_session(source_ref)
    if source_row is None:
        raise ValueError('Source session does not exist.')
    origin = source_row.record

    allowed, work_id = set(), current.work_order_id
    while work_id and work_id not in allowed:
        work = host.store.load_work_order(work_id).record
        if work.task_id != request.task_id:
            raise ValueError('Source work ancestry crosses task authorization.')
        if (
            work.exit_review_for
            or work.expert_id == 'conductor'
            or work.research_stage.endswith(':challenge')
        ):
            raise ValueError('Artifact source must belong to author work, not a review.')
        allowed.add(work_id)
        work_id = work.replacement_of
    if (
        origin.task_id != request.task_id
        or origin.work_order_id not in allowed
        or origin.role != 'expert'
        or origin.repair_of_session_id
        or (origin.session_id != current.session_id and origin.status not in ('finished', 'blocked'))
    ):
        raise ValueError(
            'Source must be this session or a settled author attempt of this work/replaced work.'
        )

    if os.path.islink(request.session_dir):
        raise ValueError('Session directory must not be a symlink.')
    cur_session_dir = Path(request.session_dir).resolve(strict=True)
    if origin.session_id == current.session_id:
        origin_dir = cur_session_dir
    else:
        sibling = cur_session_dir.parent / origin.session_id
        if sibling.is_dir() and not os.path.islink(sibling):
            origin_dir = sibling.resolve(strict=True)
        else:
            raise ValueError('Local source session directory is unavailable.')

    out_root = _resolve_session_subdir(origin_dir, 'out')
    rel_posix = PurePosixPath(rel_path)
    if (
        rel_posix.is_absolute()
        or len(rel_posix.parts) < 2
        or rel_posix.parts[0] not in ('out', f'out-{origin.session_id}')
        or any(part in ('', '.', '..') for part in rel_posix.parts)
    ):
        raise ValueError('Artifact source path must identify a regular file under session out/.')
    inner_rel = PurePosixPath(*rel_posix.parts[1:])
    target = _assert_no_symlink_chain(out_root, inner_rel)
    resolved_target = target.resolve(strict=True)
    if (
        resolved_target == out_root
        or not resolved_target.is_relative_to(out_root)
        or not resolved_target.is_file()
        or os.path.islink(target)
    ):
        raise ValueError('Artifact source path must identify a regular file under session out/.')
    return resolved_target


def local_receive_artifact(host, request, source: dict, *, cancelled=None) -> bytes:
    if cancelled and cancelled():
        raise InterruptedError('Artifact reception cancelled.')
    validate_source(source)
    target = _resolve_local_artifact_source(host, request, source['source_ref'], source['path'])
    size = target.stat().st_size
    if size > MAX_ARTIFACT_SOURCE_BYTES:
        raise ValueError(f'Artifact exceeds maximum byte limit ({MAX_ARTIFACT_SOURCE_BYTES}).')
    if size != source['expected_bytes']:
        raise ValueError(f'Artifact byte size ({size}) did not match expected_bytes ({source["expected_bytes"]}).')
    data = target.read_bytes()
    if len(data) != source['expected_bytes']:
        raise ValueError('Artifact byte size changed during read.')
    return data


def local_receive_batch_plan(host, request, source: dict, *, cancelled=None) -> tuple[bytes, dict]:
    if cancelled and cancelled():
        raise InterruptedError('Artifact plan reception cancelled.')
    validate_batch_source(source)
    target = _resolve_local_artifact_source(host, request, source['source_ref'], source['path'])
    size = target.stat().st_size
    if size < 1 or size > MAX_ARTIFACT_BATCH_PLAN_BYTES:
        raise ValueError('Artifact plan must be between 1 byte and 8 MiB.')
    data = target.read_bytes()
    if not data or len(data) > MAX_ARTIFACT_BATCH_PLAN_BYTES:
        raise ValueError('Artifact plan must be between 1 byte and 8 MiB.')
    return data, {'status': 'succeeded', 'bytes': len(data), 'cleanup_confirmed': True}


def local_receive_batch_files(
    host,
    request,
    source: dict,
    items: list[dict],
    *,
    receiver,
    cancelled=None,
) -> dict:
    validate_batch_source(source)
    if not isinstance(items, list):
        raise ValueError('Artifact batch items must be a list.')
    total_bytes = 0
    for idx, item in enumerate(items):
        if cancelled and cancelled():
            return {
                'status': 'cancelled',
                'error': 'Artifact batch reception cancelled.',
                'cleanup_confirmed': True,
            }
        try:
            target = _resolve_local_artifact_source(host, request, source['source_ref'], item['path'])
            size = target.stat().st_size
            if size < 1 or size > MAX_ARTIFACT_SOURCE_BYTES:
                return {
                    'status': 'failed',
                    'error': f'Batch item {item["path"]!r} size ({size}) is outside allowed bounds.',
                    'cleanup_confirmed': True,
                }
            expected_bytes = item.get('expected_bytes')
            if expected_bytes is not None and size != expected_bytes:
                return {
                    'status': 'failed',
                    'error': f'Batch item {item["path"]!r} byte size ({size}) != expected_bytes ({expected_bytes}).',
                    'cleanup_confirmed': True,
                }
            data = target.read_bytes()
            total_bytes += len(data)
            receiver(
                {
                    'index': idx,
                    'relative_path': item['relative_path'],
                    'media_type': item['media_type'],
                    'bytes': len(data),
                },
                data,
            )
        except Exception as error:
            return {
                'status': 'failed',
                'error': str(error),
                'cleanup_confirmed': True,
            }
    return {
        'status': 'succeeded',
        'count': len(items),
        'total_bytes': total_bytes,
        'cleanup_confirmed': True,
    }
