"""Display and transfer the tool snapshot available in the local transcript."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from uuid import uuid4

from plumb.cli.i18n import tr


_GAP_NOTICE = re.compile(r'\[\.\.\. plumb: truncated \d+ middle (?:bytes|chars) of (?:stdout|stderr)\b')
REQUEST_FIELDS = frozenset({'arguments', 'command', 'input', 'request', 'params', 'args'})
BODY_FIELDS = frozenset({'text', 'content', 'stdout', 'stderr', 'aggregatedOutput', 'contentItems'})


def tool_record(entry):
    return {key: getattr(entry, key, None) for key in (
        'key', 'agent_id', 'session_id', 'turn_id', 'created_at', 'command',
        'text', 'item', 'status', 'exit_code', 'streaming', 'stream_outcome')}


def decode_field(value):
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


def received_result(item):
    # A provider may echo an earlier view alongside the authoritative host receipt.
    # Decode only the selected envelope. A JSON document inside it is still content.
    if 'result' in item:
        return decode_field(item['result'])
    if item.get('contentItems'):
        contents = [decode_field(row['text']) if isinstance(row.get('text'), str) else row
                    for row in item['contentItems']]
        return contents[0] if len(contents) == 1 else contents
    fields = {key: value for key, value in item.items()
              if key not in ('id', 'callId', 'origin', 'type', 'tool', 'name', 'arguments',
                             'command', 'status', 'contentItems')}
    return fields or None


def _range_flags(value):
    if isinstance(value, str):
        if _GAP_NOTICE.search(value):
            yield 'gap'
    if isinstance(value, list):
        for row in value:
            yield from _range_flags(row)
    if not isinstance(value, dict):
        return
    if value.get('truncated') is True:
        yield 'gap'
    if value.get('content_omitted') is True:
        yield 'omitted'
    if value.get('has_more') is True or value.get('next_offset') is not None:
        yield 'more'
    elif isinstance(value.get('offset'), int) and value['offset'] > 0:
        yield 'page'
    for key, part in value.items():
        # An offset in a request is not a receipt for a page of output.
        if key in REQUEST_FIELDS or (key in BODY_FIELDS and not isinstance(part, str)):
            continue
        yield from _range_flags(part)


def record_scope(record, result=None):
    if result is None:
        result = received_result(record.get('item') or {})
    flags = set(_range_flags(result))
    if _GAP_NOTICE.search(record.get('text') or ''):
        flags.add('gap')
    notes = []
    if record.get('streaming'):
        notes.append(tr('正在接收', 'Receiving output'))
    elif record.get('stream_outcome') in ('failed', 'interrupted', 'turn_completed'):
        notes.append(tr('本轮结束时仍在接收', 'Output was still arriving at turn end'))
    if 'gap' in flags:
        notes.append(tr('含截断标记', 'Truncation indicated'))
    if 'omitted' in flags:
        notes.append(tr('回执省略了内容', 'Content omitted'))
    if 'more' in flags:
        notes.append(tr('还有后续页', 'More pages available'))
    elif 'page' in flags:
        notes.append(tr('从中途开始的分页记录', 'Page starts after the beginning'))
    return ' · '.join(notes) or tr('来源完整性未知', 'Source completeness unknown')


def record_text(record, task_id):
    note = tr('仅含记录时已收到的内容。', 'Snapshot of received content. ') + record_scope(record)
    return json.dumps({'task_id': task_id, 'content_role': 'recorded_tool_snapshot',
                       'source_note': note,
                       **record}, ensure_ascii=False, indent=2) + '\n'


def copy_record(text):
    # OSC52 has no portable success receipt. Use a local clipboard provider whose
    # completed process acknowledges the write; remote terminals use explicit export.
    if os.environ.get('SSH_CONNECTION') or os.environ.get('SSH_TTY'):
        raise ValueError(tr(
            '远程终端无法确认本机剪贴板。按 x 导出所选内容。',
            'Cannot confirm local clipboard over SSH. Press x to export the selection.',
        ))
    command = _clipboard_command()
    if command is None:
        raise ValueError(tr(
            '当前环境没有可确认的剪贴板接口。按 x 导出所选内容。',
            'No verifiable clipboard backend found. Press x to export the selection.',
        ))
    try:
        result = subprocess.run(command, input=text.encode('utf-8'), stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(tr(
            '剪贴板未确认写入。按 x 导出所选内容。',
            'Clipboard write unconfirmed. Press x to export the selection.',
        )) from error
    if result.returncode:
        raise ValueError(tr(
            '剪贴板写入失败。按 x 导出所选内容。',
            'Clipboard write failed. Press x to export the selection.',
        ))


def _clipboard_command():
    if sys.platform == 'darwin' and (program := shutil.which('pbcopy')):
        return [program]
    if os.environ.get('WAYLAND_DISPLAY') and (program := shutil.which('wl-copy')):
        return [program, '--type', 'text/plain;charset=utf-8']
    if os.environ.get('DISPLAY') and (program := shutil.which('xclip')):
        return [program, '-selection', 'clipboard', '-in']
    return None


def _safe_export_name(suggested_name):
    if not isinstance(suggested_name, str) or not suggested_name.strip():
        return 'tool-record-' + uuid4().hex + '.txt'
    base = Path(suggested_name.strip().replace('\\', '/')).name
    stem = re.sub(r'[^A-Za-z0-9._-]+', '_', Path(base).stem).strip('._-') or 'record'
    suffix = re.sub(r'[^A-Za-z0-9.]+', '', Path(base).suffix)
    if not suffix or len(suffix) > 12 or not suffix.startswith('.'):
        suffix = '.txt'
    return f'{stem[:64]}-{uuid4().hex[:8]}{suffix}'


def export_record(text, workspace, *, suggested_name=None):
    directory = Path(workspace).resolve(strict=True) / 'terminal-exports'
    directory.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    name = _safe_export_name(suggested_name)
    try:
        return _write_private(descriptor, directory, name, text)
    finally:
        os.close(descriptor)


def _write_private(directory_fd, directory, name, text):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(name, flags, 0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(text.encode('utf-8'))
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        os.unlink(name, dir_fd=directory_fd)
        raise
    return directory / name
