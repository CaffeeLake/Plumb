"""Durable process ownership; a lease expiry alone never proves execution has stopped."""

from collections import OrderedDict
import fcntl
import json
import os
import re
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from plumb.contracts import Evidence
from plumb.persistence.session_resources import pending_session_resources
from plumb.persistence.source_runtime import RuntimeBusy

# ``{session_id}-process-stream-{seq}`` frame receipts written while codex runs.
_STREAM_BLOB = re.compile(r'^(?P<session_id>.+)-process-stream-(?P<seq>[0-9]+)$')
_SAFE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,100}')
_FRAME_FIELDS = ('wall', 'kind', 'text', 'event', 'item_id', 'status',
                 'command', 'exit_code', 'thread_id', 'turn_id',
                 'plan', 'message_phase', 'item')

_CACHE_LOCK = threading.Lock()
_JSONL_OFFSET_CACHE: OrderedDict[tuple[str, int], tuple[int, int]] = OrderedDict()
_JSONL_EOF_CACHE: OrderedDict[str, tuple[int, int, int, int]] = OrderedDict()
_LEGACY_DIR_CACHE: OrderedDict[str, tuple[int, int, bool, dict[str, list[tuple[int, str]]]]] = OrderedDict()
_MAX_OFFSET_CACHE = 8192
_MAX_EOF_CACHE = 4096
_MAX_LEGACY_CACHE = 512
_STREAM_LISTENERS_LOCK = threading.Lock()
_STREAM_LISTENERS: dict[str, dict[int, object]] = {}
_STREAM_LISTENER_SEQ = 0


def register_stream_listener(root: Path | str, callback):
    """Register an in-process wakeup callback invoked after each JSONL frame append."""
    global _STREAM_LISTENER_SEQ
    key = str(Path(root).resolve())
    with _STREAM_LISTENERS_LOCK:
        _STREAM_LISTENER_SEQ += 1
        token = _STREAM_LISTENER_SEQ
        _STREAM_LISTENERS.setdefault(key, {})[token] = callback

    def unregister() -> None:
        with _STREAM_LISTENERS_LOCK:
            bucket = _STREAM_LISTENERS.get(key)
            if bucket is not None:
                bucket.pop(token, None)
                if not bucket:
                    _STREAM_LISTENERS.pop(key, None)

    return unregister


def _notify_stream_listeners(root: Path, path: Path) -> None:
    key = str(root.resolve())
    with _STREAM_LISTENERS_LOCK:
        callbacks = tuple((_STREAM_LISTENERS.get(key) or {}).values())
    for callback in callbacks:
        try:
            callback(path)
        except Exception:
            pass


def _cache_put(cache: OrderedDict, key, value, limit: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


def _validate_stream_path(root: Path, parent: Path, path: Path, *, create_parents: bool = False) -> None:
    root_p = Path(root)
    resolved_root = root_p.resolve()
    path_p = Path(path)
    try:
        rel = path_p.relative_to(root_p)
    except ValueError:
        try:
            rel = path_p.relative_to(resolved_root)
        except ValueError:
            raise ValueError('Stream path escapes the evidence store root') from None
    if not rel.parts or '..' in rel.parts:
        raise ValueError('Stream path escapes the evidence store root')
    # Walk unresolved components strictly below ``resolved_root`` so OS top-level aliases
    # above ``root`` (e.g. macOS /var -> /private/var) are allowed while ANY symlink inside
    # ``root`` (whether pointing inside or outside) is rejected BEFORE mkdir or open.
    cursor = resolved_root
    for idx, part in enumerate(rel.parts):
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError('Stream path must not be a symlink')
        if create_parents and idx < len(rel.parts) - 1 and not cursor.exists():
            cursor.mkdir(mode=0o700, exist_ok=True)
    resolved_path = path_p.resolve()
    if not resolved_path.is_relative_to(resolved_root):
        raise ValueError('Stream path escapes the evidence store root')
    if path_p.is_symlink() or (parent != root_p and Path(parent).is_symlink()):
        raise ValueError('Stream path must not be a symlink')


def append_jsonl_frame(root: Path, path: Path, body: dict, *, dir_ready: bool = False) -> None:
    """Append one single-line JSON frame using buffered O_APPEND without per-frame fsync."""
    parent = path.parent
    if not dir_ready:
        _validate_stream_path(root, parent, path, create_parents=True)
    payload = (json.dumps(body, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        _validate_stream_path(root, parent, path, create_parents=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            view = view[written:]
    finally:
        os.close(descriptor)
    _notify_stream_listeners(root, path)


def _frame_seq(body: dict) -> int | None:
    seq = body.get('seq')
    if type(seq) is int:
        return seq
    phase = body.get('phase')
    if isinstance(phase, str) and phase.startswith('stream-'):
        suffix = phase[len('stream-'):]
        if suffix.isdigit():
            return int(suffix)
    return None


def peek_jsonl_eof_seq(stream_path: Path, *, st=None) -> int:
    """Return the highest committed sequence number in ``stream_path`` using an O(1) tail read."""
    if st is None:
        try:
            st = os.stat(stream_path, follow_symlinks=False)
        except OSError:
            return 0
    path_str = str(stream_path)
    ino, size, mtime_ns = st.st_ino, st.st_size, st.st_mtime_ns
    if size == 0:
        return 0
    with _CACHE_LOCK:
        eof = _JSONL_EOF_CACHE.get(path_str)
        if eof is not None and eof[2] == ino and eof[1] == size and eof[3] == mtime_ns:
            return eof[0]
    try:
        descriptor = os.open(stream_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return 0
    try:
        with os.fdopen(descriptor, 'rb') as source:
            window = 65536
            while True:
                seek_pos = max(0, size - window)
                if seek_pos > 0:
                    source.seek(seek_pos)
                else:
                    source.seek(0)
                chunk = source.read()
                last_nl = chunk.rfind(b'\n')
                if last_nl >= 0:
                    complete = chunk[:last_nl + 1]
                    new_offset = seek_pos + len(complete)
                    lines = complete.split(b'\n')[:-1]
                    # If seek_pos > 0, lines[0] may start mid-line; scan from the end for the last valid seq.
                    min_idx = 1 if (seek_pos > 0 and len(lines) > 1) else 0
                    for idx in range(len(lines) - 1, min_idx - 1, -1):
                        raw_line = lines[idx]
                        if not raw_line:
                            continue
                        try:
                            body = json.loads(raw_line)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                        if isinstance(body, dict):
                            seq = _frame_seq(body)
                            if seq is not None:
                                if idx == len(lines) - 1:
                                    with _CACHE_LOCK:
                                        _cache_put(_JSONL_OFFSET_CACHE, (path_str, seq), (new_offset, ino), _MAX_OFFSET_CACHE)
                                        if new_offset == size:
                                            _cache_put(_JSONL_EOF_CACHE, path_str, (seq, new_offset, ino, mtime_ns), _MAX_EOF_CACHE)
                                return seq
                if seek_pos == 0:
                    return 0
                window *= 2
    except OSError:
        return 0


def _read_jsonl_frames_with_status(
    stream_path: Path, initial_seq: int, *, st=None,
) -> tuple[list[tuple[int, dict]], int, bool]:
    """Incrementally read JSONL stream frames and report whether the file was cleanly drained to EOF."""
    if st is None:
        try:
            st = os.stat(stream_path, follow_symlinks=False)
        except FileNotFoundError:
            return [], initial_seq, True
        except OSError:
            return [], initial_seq, False
    path_str = str(stream_path)
    ino, size, mtime_ns = st.st_ino, st.st_size, st.st_mtime_ns
    if size == 0:
        return [], initial_seq, True
    start_offset = 0
    with _CACHE_LOCK:
        eof = _JSONL_EOF_CACHE.get(path_str)
        if eof is not None:
            eof_seq, eof_offset, eof_ino, eof_mtime = eof
            if eof_ino == ino and eof_offset == size and eof_mtime == mtime_ns and initial_seq >= eof_seq:
                return [], initial_seq, True
        cached = _JSONL_OFFSET_CACHE.get((path_str, initial_seq))
        if cached is not None and cached[1] == ino and cached[0] <= size:
            start_offset = cached[0]
            if start_offset == size:
                return [], initial_seq, True
        elif eof is not None and eof[2] == ino and initial_seq == eof[0] and eof[1] <= size:
            start_offset = eof[1]
    try:
        descriptor = os.open(stream_path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return [], initial_seq, True
    except OSError:
        return [], initial_seq, False
    try:
        with os.fdopen(descriptor, 'rb') as source:
            if start_offset > 0:
                source.seek(start_offset)
            raw = source.read()
    except OSError:
        return [], initial_seq, False
    last_newline = raw.rfind(b'\n')
    if last_newline < 0:
        return [], initial_seq, False
    complete = raw[:last_newline + 1]
    new_offset = start_offset + len(complete)
    records = []
    max_seq = initial_seq
    for line in complete.split(b'\n')[:-1]:
        if not line:
            continue
        try:
            body = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(body, dict):
            continue
        seq = _frame_seq(body)
        if seq is None:
            continue
        if seq > max_seq:
            max_seq = seq
        if seq > initial_seq:
            records.append((seq, body))
    drained = new_offset == size
    with _CACHE_LOCK:
        _cache_put(_JSONL_OFFSET_CACHE, (path_str, max_seq), (new_offset, ino), _MAX_OFFSET_CACHE)
        if drained:
            _cache_put(_JSONL_EOF_CACHE, path_str, (max_seq, new_offset, ino, mtime_ns), _MAX_EOF_CACHE)
    return records, max_seq, drained


def read_jsonl_frames(stream_path: Path, initial_seq: int, *, st=None) -> tuple[list[tuple[int, dict]], int]:
    """Incrementally read JSONL stream frames past ``initial_seq`` using byte-offset cursors."""
    records, max_seq, _drained = _read_jsonl_frames_with_status(stream_path, initial_seq, st=st)
    return records, max_seq


def _evict_legacy_dir_cache(directory: Path) -> None:
    with _CACHE_LOCK:
        _LEGACY_DIR_CACHE.pop(str(directory), None)


def legacy_stream_blobs(
    directory: Path,
    *,
    has_streams_dir: bool,
    scan_status_out: dict | None = None,
) -> dict[str, tuple[tuple[int, str], ...]]:
    """Return sorted legacy ``*-process-stream-*.blob`` entries keyed by session/turn ID."""
    try:
        dir_stat = os.stat(directory)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError:
        if isinstance(scan_status_out, dict):
            scan_status_out['dir_ok'] = False
        return {}
    key = str(directory)
    ino, mtime_ns = dir_stat.st_ino, dir_stat.st_mtime_ns
    now_ns = time.time_ns()
    with _CACHE_LOCK:
        cached = _LEGACY_DIR_CACHE.get(key)
        if cached is not None and cached[1] == ino and (
            cached[2] or (cached[0] == mtime_ns and abs(now_ns - mtime_ns) >= 50_000_000)
        ):
            _LEGACY_DIR_CACHE.move_to_end(key)
            return cached[3]
    raw_blobs: dict[str, dict[int, str]] = {}
    total_entries = 0
    try:
        with os.scandir(directory) as it:
            for entry in it:
                total_entries += 1
                name = entry.name
                if '-process-stream-' not in name or not name.endswith('.blob') or entry.is_symlink():
                    continue
                stem = name[:-len('.blob')]
                if not _SAFE_ID.fullmatch(stem):
                    continue
                match = _STREAM_BLOB.match(stem)
                if match is None:
                    continue
                session_id, seq = match.group('session_id'), int(match.group('seq'))
                raw_blobs.setdefault(session_id, {}).setdefault(seq, stem)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError:
        if isinstance(scan_status_out, dict):
            scan_status_out['dir_ok'] = False
        return {}
    blobs: dict[str, tuple[tuple[int, str], ...]] = {
        sid: tuple((seq, seq_map[seq]) for seq in sorted(seq_map))
        for sid, seq_map in raw_blobs.items()
    }
    frozen = has_streams_dir and total_entries >= 2000
    stable_mtime = False
    if not frozen and abs(now_ns - mtime_ns) >= 50_000_000:
        try:
            post_stat = os.stat(directory)
            stable_mtime = post_stat.st_ino == ino and post_stat.st_mtime_ns == mtime_ns
        except OSError:
            stable_mtime = False
    if frozen or stable_mtime:
        with _CACHE_LOCK:
            _cache_put(_LEGACY_DIR_CACHE, key, (mtime_ns, ino, frozen, blobs), _MAX_LEGACY_CACHE)
    return blobs


def read_legacy_frames(directory, session_id, rows, cutoff, read, *, undrained_out=None):
    """A failed read can recover. Invalid bytes in a published, immutable blob cannot."""
    from plumb.contracts.i18n import tr

    wall = 0
    for seq, identifier in rows:
        if seq <= cutoff:
            continue
        try:
            raw = read(identifier)
        except (OSError, ValueError) as err:
            if isinstance(err, FileNotFoundError):
                # Re-enumerate next time in case a cached directory listing is stale.
                _evict_legacy_dir_cache(directory)
            if undrained_out is not None:
                undrained_out.add(session_id)
            break
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if (
            not isinstance(body, dict)
            or not isinstance(body.get('kind'), str)
            or not isinstance(body.get('wall') or 0, (int, float))
        ):
            body = {
                'item_id': f'stream-gap-{seq}', 'wall': wall,
                'kind': 'error', 'event': 'stream_gap',
                'text': tr(
                    f'消息流 {session_id} 的第 {seq} 帧已损坏，已跳过该帧。',
                    f'Skipped corrupt frame {seq} in stream {session_id}.',
                ),
            }
        body['session_id'] = session_id
        wall = body.get('wall') or wall
        yield seq, body


def _boot_id():
    try:
        value = Path('/proc/sys/kernel/random/boot_id').read_text(encoding='utf-8').strip()
    except OSError:
        return None
    return value or None


def _proc_starttime(pid):
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
    except OSError:
        return None
    rpar = stat.rfind(')')
    if rpar < 0:
        return None
    fields = stat[rpar + 2:].split()
    if len(fields) <= 19:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _process_identity(pid):
    if not isinstance(pid, int) or pid <= 0:
        return None
    boot_id = _boot_id()
    starttime = _proc_starttime(pid)
    if boot_id is None and starttime is None:
        return None
    identity = {}
    if boot_id is not None:
        identity['boot_id'] = boot_id
    if starttime is not None:
        identity['starttime'] = starttime
    return identity


def fast_forward_stream_cursors(evidence, task_id: str, *, exclude_session_ids=()) -> dict[str, int]:
    """Build EOF stream cursors for a task without replaying historical frame bodies."""
    if evidence is None:
        return {}
    directory = evidence.root / task_id
    if not directory.is_dir():
        return {}
    excluded = set(exclude_session_ids or ())
    cursors: dict[str, int] = {}
    jsonl_sessions: set[str] = set()
    streams_dir = directory / 'streams'
    has_streams_dir = streams_dir.is_dir() and not streams_dir.is_symlink()
    if has_streams_dir:
        try:
            with os.scandir(streams_dir) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith('.jsonl') or entry.is_symlink():
                        continue
                    session_id = name[:-len('.jsonl')]
                    jsonl_sessions.add(session_id)
                    if session_id in excluded:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    eof_seq = peek_jsonl_eof_seq(Path(entry.path), st=st)
                    if eof_seq > 0:
                        cursors[session_id] = eof_seq
        except OSError:
            pass
    legacy = legacy_stream_blobs(directory, has_streams_dir=has_streams_dir)
    for session_id, rows in legacy.items():
        if session_id in jsonl_sessions or session_id in excluded:
            continue
        max_seq = max((seq for seq, _ in rows), default=0)
        if max_seq > 0:
            cursors[session_id] = max_seq
    return cursors


def stream_frames(
    evidence, task_id, cursors=None, *, only_session_ids=None, undrained_out=None, scan_status_out=None,
):
    """List live-stream frame receipts past the per-session cursors.

    Sequence numbers compare as integers (stream-10 outranks stream-2); frames return in
    wall-clock order for one coherent digest, and the returned cursors are the new tails.
    """
    cursors = dict(cursors) if cursors else {}
    initial_cursors = dict(cursors)
    allowed = set(only_session_ids) if only_session_ids is not None else None
    seen_sids: set[str] = set()
    if isinstance(scan_status_out, dict):
        scan_status_out['dir_ok'] = True
        scan_status_out['seen_sids'] = seen_sids
    if evidence is None:  # a service built without an evidence root has no frames to list
        return [], cursors
    directory = evidence.root / task_id
    try:
        dir_st = os.lstat(directory)
    except (FileNotFoundError, NotADirectoryError):
        return [], cursors
    except OSError:
        if isinstance(scan_status_out, dict):
            scan_status_out['dir_ok'] = False
        if undrained_out is not None and allowed:
            undrained_out.update(allowed)
        return [], cursors
    if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
        return [], cursors

    emitted = []
    jsonl_sessions = set()
    streams_dir = directory / 'streams'
    try:
        streams_st = os.lstat(streams_dir)
        has_streams_dir = stat.S_ISDIR(streams_st.st_mode) and not stat.S_ISLNK(streams_st.st_mode)
    except (FileNotFoundError, NotADirectoryError):
        has_streams_dir = False
    except OSError:
        has_streams_dir = False
        if isinstance(scan_status_out, dict):
            scan_status_out['dir_ok'] = False
        if undrained_out is not None and allowed:
            undrained_out.update(allowed)

    if allowed is not None and not allowed:
        return [], cursors
    if has_streams_dir and allowed is not None:
        for session_id in allowed:
            file_path = streams_dir / f'{session_id}.jsonl'
            try:
                st = file_path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                seen_sids.add(session_id)
                if undrained_out is not None:
                    undrained_out.add(session_id)
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            jsonl_sessions.add(session_id)
            seen_sids.add(session_id)
            initial_seq = initial_cursors.get(session_id, 0)
            records, max_seq, drained = _read_jsonl_frames_with_status(file_path, initial_seq, st=st)
            if not drained and undrained_out is not None:
                undrained_out.add(session_id)
            if max_seq > cursors.get(session_id, 0):
                cursors[session_id] = max_seq
            for seq, body in records:
                emitted.append({'session_id': session_id, 'seq': seq, **{
                    key: body[key] for key in _FRAME_FIELDS if key in body}})
        if len(jsonl_sessions) == len(allowed):
            emitted.sort(key=lambda frame: (frame.get('wall') or 0.0, frame['session_id'], frame['seq']))
            return emitted, cursors
    elif has_streams_dir:
        try:
            with os.scandir(streams_dir) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith('.jsonl') or entry.is_symlink():
                        continue
                    session_id = name[:-len('.jsonl')]
                    jsonl_sessions.add(session_id)
                    seen_sids.add(session_id)
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        if undrained_out is not None:
                            undrained_out.add(session_id)
                        continue
                    initial_seq = initial_cursors.get(session_id, 0)
                    records, max_seq, drained = _read_jsonl_frames_with_status(Path(entry.path), initial_seq, st=st)
                    if not drained and undrained_out is not None:
                        undrained_out.add(session_id)
                    if max_seq > cursors.get(session_id, 0):
                        cursors[session_id] = max_seq
                    for seq, body in records:
                        emitted.append({'session_id': session_id, 'seq': seq, **{
                            key: body[key] for key in _FRAME_FIELDS if key in body}})
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            if isinstance(scan_status_out, dict):
                scan_status_out['dir_ok'] = False
    # Backward compatibility: read legacy flat ``*-process-stream-*.blob`` files only when
    # that session does not have a JSONL stream log.
    legacy_scan = {'dir_ok': True}
    legacy = legacy_stream_blobs(directory, has_streams_dir=has_streams_dir, scan_status_out=legacy_scan)
    if not legacy_scan.get('dir_ok', True):
        if isinstance(scan_status_out, dict):
            scan_status_out['dir_ok'] = False
        if undrained_out is not None and allowed:
            undrained_out.update(allowed - jsonl_sessions)
    for session_id, rows in legacy.items():
        if session_id in jsonl_sessions:
            continue
        seen_sids.add(session_id)
        if allowed is not None and session_id not in allowed:
            continue
        cutoff = initial_cursors.get(session_id, 0)
        for seq, body in read_legacy_frames(
            directory, session_id, rows, cutoff, lambda ident: evidence.read_bytes(task_id, ident),
            undrained_out=undrained_out,
        ):
            cursors[session_id] = seq
            emitted.append({'session_id': session_id, 'seq': seq, **{
                key: body[key] for key in _FRAME_FIELDS if key in body}})
    emitted.sort(key=lambda frame: (frame.get('wall') or 0.0, frame['session_id'], frame['seq']))
    return emitted, cursors


@contextmanager
def execution_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeBusy('The original coordinator or child process still owns execution.') from None
        yield descriptor
    finally:
        # Children inherit this open-file description. Explicit LOCK_UN would release their lock.
        os.close(descriptor)


class SessionRuntime:
    def __init__(self, evidence, task_id, session_id):
        self.evidence, self.task_id, self.session_id = evidence, task_id, session_id
        self._stream_seq = 0
        self._streams_dir_ready = False
        self._stream_lock = threading.Lock()

    @staticmethod
    def lock_path_for(evidence_root: Path, task_id: str, session_id: str) -> Path:
        return Path(evidence_root) / task_id / f'.{session_id}-process.lock'

    def lock_path(self) -> Path:
        return self.lock_path_for(self.evidence.root, self.task_id, self.session_id)

    def lock(self):
        return execution_lock(self.lock_path())

    def _stream_path(self) -> Path:
        if not _SAFE_ID.fullmatch(self.task_id) or not _SAFE_ID.fullmatch(self.session_id):
            raise ValueError('Invalid stream identifier')
        return self.evidence.root / self.task_id / 'streams' / f'{self.session_id}.jsonl'

    def publish_stream(self, event):
        raw_phase = event['phase']
        with self._stream_lock:
            if isinstance(raw_phase, str) and raw_phase.startswith('stream-') and raw_phase[len('stream-'):].isdigit():
                requested = int(raw_phase[len('stream-'):])
                seq = requested if requested > self._stream_seq else self._stream_seq + 1
            else:
                seq = self._stream_seq + 1
            self._stream_seq = seq
            phase = f'stream-{seq}'
            body = {**event, 'phase': phase, 'seq': seq,
                    'task_id': self.task_id, 'session_id': self.session_id, 'simulation': True}
            if not hasattr(self.evidence, 'root'):
                return self.evidence.put(self.task_id, f'{self.session_id}-process-{phase}',
                                         json.dumps(body, sort_keys=True).encode(), kind='session_runtime')
            stream_path = self._stream_path()
            append_jsonl_frame(self.evidence.root, stream_path, body, dir_ready=self._streams_dir_ready)
            self._streams_dir_ready = True
        return Evidence(
            id=f'{self.session_id}-process-{phase}',
            task_id=self.task_id,
            kind='session_runtime',
            uri_or_blob_ref=f'{self.task_id}/streams/{self.session_id}.jsonl#{seq}',
            created_at=time.time(),
            simulation=True,
        )

    def _snapshot_unconfirmed_external_ops(self) -> list[str] | None:
        import sqlite3

        bound_fn = getattr(self.evidence, 'bound_repository', None)
        repo = bound_fn() if callable(bound_fn) else None
        try:
            pending = pending_session_resources(repo, self.task_id, self.session_id)
        except (OSError, RuntimeBusy, sqlite3.Error):
            # A busy repository must not prevent publication of the negative receipt.
            return None
        return sorted(pending) if pending is not None else None

    def append(self, event):
        phase = event['phase']
        if phase.startswith('stream-') or phase == 'host-output':
            return self.publish_stream(event)
        body = {**event, 'task_id': self.task_id, 'session_id': self.session_id, 'simulation': True}
        if 'process_group' in body and 'process_identity' not in body:
            target_pid = body.get('pid') or body.get('process_group')
            if identity := _process_identity(target_pid):
                body['process_identity'] = identity
        if (
            phase in ('result', 'settlement_busy', 'finished', 'native-goal')
            and 'cleanup_confirmed' in body
            and body.get('cleanup_confirmed') is not True
            and 'unconfirmed_external_ops_at_receipt' not in body
        ):
            snap_ops = self._snapshot_unconfirmed_external_ops()
            if snap_ops is not None:
                body['unconfirmed_external_ops_at_receipt'] = snap_ops
        return self.evidence.put(self.task_id, f'{self.session_id}-process-{phase}',
                                 json.dumps(body, sort_keys=True).encode(), kind='session_runtime')

    def read(self, phase):
        identifier = f'{self.session_id}-process-{phase}'
        # A preflight is_file() can collapse storage errors into a missing receipt.
        try:
            raw = self.evidence.read_bytes(self.task_id, identifier)
        except FileNotFoundError:
            return None
        receipt = json.loads(raw)
        if not isinstance(receipt, dict):
            raise ValueError(f'Invalid {phase} receipt for session {self.session_id}')
        return receipt

    def record_not_started(self, *, phase='preparation', reason='', error_kind=None,
                           exception_type=None, traceback_ref=None) -> bool:
        """Persist an explicit append-only not_started terminal receipt when no process was launched.

        Refuses to write if a launch handshake or child process group already exists, and never
        forges a ``finished`` receipt or ``process_group``.
        """
        if self.read('spawned') is not None or self._process_groups():
            return False
        if self.read('not_started') is not None:
            return True
        event = {
            'phase': 'not_started',
            'terminal_state': 'not_started',
            'process_started': False,
            'turn_start_attempted': False,
            'cleanup_confirmed': True,
            'failure_phase': phase,
            'reason': str(reason or ''),
        }
        if error_kind:
            event['error_kind'] = error_kind
        if exception_type:
            event['exception_type'] = exception_type
        if traceback_ref:
            event['traceback_ref'] = traceback_ref
        self.append(event)
        return True

    def lifecycle_receipt(self, legacy_expired=False):
        """Single source of truth for session terminal lifecycle and cleanup confirmation."""
        native_goal = self.read('native-goal')
        if isinstance(native_goal, dict) and 'cleanup_confirmed' in native_goal and native_goal.get('cleanup_confirmed') is not True:
            return {
                'cleanup_confirmed': False,
                'terminal_state': 'cleanup_unknown',
                'process_started': True,
                'turn_start_attempted': None,
                'basis': 'native_goal_cleanup_unconfirmed',
                'reason': 'Native goal cleanup was not confirmed.',
            }
        groups = self._process_groups()
        not_started = self.read('not_started')
        if isinstance(not_started, dict) and not groups:
            confirmed = not_started.get('cleanup_confirmed') is True and not_started.get('process_started') is False
            return {
                'cleanup_confirmed': confirmed,
                'terminal_state': 'not_started' if confirmed else 'cleanup_unknown',
                'process_started': False,
                'turn_start_attempted': False if confirmed else not_started.get('turn_start_attempted'),
                'basis': 'not_started_receipt',
                'reason': 'Explicit not_started receipt confirmed no process was launched.' if confirmed
                else 'not_started receipt did not confirm pre-start cleanup.',
            }
        finished = self.read('finished')
        result = self.read('result')
        settlement_busy = self.read('settlement_busy')
        if isinstance(finished, dict) and 'cleanup_confirmed' in finished and finished.get('cleanup_confirmed') is not True:
            return {
                'cleanup_confirmed': False,
                'terminal_state': 'cleanup_unknown',
                'process_started': True,
                'turn_start_attempted': None,
                'basis': 'finished_cleanup_unconfirmed',
                'reason': 'Recorded finished receipt reported unconfirmed process cleanup.',
            }
        registered = self.read('registered')
        if isinstance(finished, dict) and finished.get('cleanup_confirmed') is True:
            local_process_confirmed = True
        elif groups:
            local_process_confirmed = all(
                _group_receipt(group, groups[group])['cleanup_confirmed']
                for group in sorted(groups)
            )
        elif isinstance(registered, dict):
            local_process_confirmed = registered.get('protocol') in ('codex-handshake/v1', 'bounded_parser/v1')
        else:
            local_process_confirmed = bool(legacy_expired)
        if isinstance(result, dict) and 'cleanup_confirmed' in result and result.get('cleanup_confirmed') is not True:
            return {
                'cleanup_confirmed': False,
                'local_process_cleanup_confirmed': local_process_confirmed,
                'terminal_state': 'cleanup_unknown',
                'process_started': bool(groups or self.read('spawned') is not None),
                'turn_start_attempted': None,
                'basis': 'result_cleanup_unconfirmed',
                'reason': 'Recorded result receipt reported unconfirmed session cleanup.',
            }
        if (
            isinstance(settlement_busy, dict)
            and 'cleanup_confirmed' in settlement_busy
            and settlement_busy.get('cleanup_confirmed') is not True
        ):
            return {
                'cleanup_confirmed': False,
                'local_process_cleanup_confirmed': local_process_confirmed,
                'terminal_state': 'cleanup_unknown',
                'process_started': bool(groups or self.read('spawned') is not None),
                'turn_start_attempted': None,
                'basis': 'settlement_busy_cleanup_unconfirmed',
                'reason': 'Recorded settlement_busy receipt reported unconfirmed session cleanup.',
            }
        if ((isinstance(finished, dict) and finished.get('cleanup_confirmed') is True)
                or (isinstance(result, dict) and result.get('cleanup_confirmed') is True)):
            return {
                'cleanup_confirmed': True,
                'terminal_state': 'exited',
                'process_started': bool(groups or self.read('spawned') is not None),
                'turn_start_attempted': None,
                'basis': 'finished_or_result_receipt',
                'reason': 'Recorded execution receipt already confirmed process cleanup.',
            }
        registered = self.read('registered')
        # Missing registration cannot erase a recorded launch, even after a legacy lease expires.
        if registered is None and not groups:
            if legacy_expired:
                return {
                    'cleanup_confirmed': True,
                    'terminal_state': 'not_started',
                    'process_started': False,
                    'turn_start_attempted': False,
                    'basis': 'legacy_expired_unregistered',
                    'reason': 'Expired legacy session lacks process ownership; lock acquisition and expired lease confirm cleanup.',
                }
            return {
                'cleanup_confirmed': False,
                'terminal_state': 'cleanup_unknown',
                'process_started': False,
                'turn_start_attempted': None,
                'basis': 'legacy_unregistered',
                'reason': 'Legacy session lacks process ownership.',
            }
        if not groups:
            if result is not None:
                # Legacy results were written only after normal, confirmed execution. A new
                # failure receipt is an observation, not proof that its process stopped.
                confirmed = result.get('cleanup_confirmed', result.get('stop_reason') != 'executor_error') is True
                return {
                    'cleanup_confirmed': confirmed,
                    'terminal_state': 'exited' if confirmed else 'cleanup_unknown',
                    'process_started': False,
                    'turn_start_attempted': None,
                    'basis': 'result_receipt',
                    'reason': 'Result or absent launch handshake confirms cleanup.' if confirmed
                    else 'Execution cleanup is not confirmed by the available receipts.',
                }
            confirmed = registered.get('protocol') in ('codex-handshake/v1', 'bounded_parser/v1')
            return {
                'cleanup_confirmed': confirmed,
                'terminal_state': 'not_started' if confirmed else 'cleanup_unknown',
                'process_started': False,
                'turn_start_attempted': False if confirmed else None,
                'basis': 'no_launch_handshake',
                'reason': 'Result or absent launch handshake confirms cleanup.' if confirmed
                else 'Execution cleanup is not confirmed by the available receipts.',
            }
        receipts = [_group_receipt(group, groups[group]) for group in sorted(groups)]
        all_confirmed = all(row['cleanup_confirmed'] for row in receipts)
        return {
            'cleanup_confirmed': all_confirmed,
            'terminal_state': 'exited' if all_confirmed else 'running',
            'process_started': True,
            'turn_start_attempted': None,
            'basis': 'process_groups_inspected',
            'reason': 'Recorded execution groups were inspected.',
            'process_groups': receipts,
        }

    def cleanup_receipt(self, legacy_expired=False):
        return self.lifecycle_receipt(legacy_expired=legacy_expired)

    def _process_groups(self):
        groups = {}
        if spawned := self.read('spawned'):
            groups[spawned['process_group']] = spawned.get('process_identity')
        finished = self.read('finished')
        if isinstance(finished, dict) and isinstance(finished.get('process_group'), int):
            groups.setdefault(finished['process_group'], finished.get('process_identity'))
        # One parsing session can launch several artifact tools. Every launch is recorded
        # before its handshake, so a freed lock alone cannot hide a surviving descendant.
        pattern = f'{self.session_id}-process-child-*.blob'
        for path in (self.evidence.root / self.task_id).glob(pattern):
            event = json.loads(self.evidence.read_bytes(self.task_id, path.stem))
            group = event['process_group']
            groups[group] = event.get('process_identity') or groups.get(group)
        return groups


def _identity_mismatch_reason(group, recorded_identity):
    if not isinstance(recorded_identity, dict):
        return None
    recorded_boot = recorded_identity.get('boot_id')
    if recorded_boot is not None:
        current_boot = _boot_id()
        if current_boot is not None and current_boot != recorded_boot:
            return 'System boot identity changed since launch.'
    recorded_start = recorded_identity.get('starttime')
    if recorded_start is not None:
        current_start = _proc_starttime(group)
        if current_start is not None and current_start != recorded_start:
            return 'Process start identity changed (PID reused after group exit).'
    return None


def _group_receipt(group, recorded_identity=None):
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return {'process_group': group, 'cleanup_confirmed': True, 'reason': 'Process group is absent.'}
    except OSError as error:
        if mismatch := _identity_mismatch_reason(group, recorded_identity):
            return {'process_group': group, 'cleanup_confirmed': True, 'reason': mismatch}
        return {'process_group': group, 'cleanup_confirmed': False,
                'reason': f'Process state is unconfirmed: {error}'}
    if mismatch := _identity_mismatch_reason(group, recorded_identity):
        return {'process_group': group, 'cleanup_confirmed': True, 'reason': mismatch}
    # Never signal a bare persisted PID: after a reboot it may belong to another process.
    return {'process_group': group, 'cleanup_confirmed': False, 'reason': 'Process group is still present.'}
