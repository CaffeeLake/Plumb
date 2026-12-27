"""Presentation of existing, author-bound documents in the history inspector."""

import base64
from collections import defaultdict
import os
from pathlib import PurePosixPath
import re
from typing import NamedTuple

from plumb.cli.expert_content import timeline_blocks
from plumb.cli.expert_transfer import record_text
from plumb.cli.i18n import tr

MAX_ARTIFACT_PREVIEW_CHARS = 200_000

_ARTIFACT_EXT_LANG_MAP = {
    '.json': 'json',
    '.jsonl': 'json',
    '.py': 'python',
    '.pyw': 'python',
    '.java': 'java',
    '.js': 'javascript',
    '.mjs': 'javascript',
    '.cjs': 'javascript',
    '.jsx': 'javascript',
    '.ts': 'typescript',
    '.tsx': 'typescript',
    '.go': 'go',
    '.rs': 'rust',
    '.c': 'c',
    '.h': 'c',
    '.cpp': 'cpp',
    '.cc': 'cpp',
    '.cxx': 'cpp',
    '.hpp': 'cpp',
    '.sh': 'bash',
    '.bash': 'bash',
    '.zsh': 'bash',
    '.yml': 'yaml',
    '.yaml': 'yaml',
    '.sql': 'sql',
    '.xml': 'xml',
    '.html': 'html',
    '.htm': 'html',
    '.toml': 'toml',
    '.php': 'php',
    '.rb': 'ruby',
    '.cs': 'csharp',
}


def _infer_artifact_fence_lang(title: str, media_type: str) -> str:
    lower_title = str(title or '').strip().lower()
    suffix = PurePosixPath(lower_title.replace('\\', '/')).suffix
    if suffix in _ARTIFACT_EXT_LANG_MAP:
        return _ARTIFACT_EXT_LANG_MAP[suffix]
    mtype = str(media_type or '').strip().lower()
    for token, lang in (
        ('json', 'json'),
        ('python', 'python'),
        ('javascript', 'javascript'),
        ('typescript', 'typescript'),
        ('yaml', 'yaml'),
        ('xml', 'xml'),
        ('html', 'html'),
        ('sql', 'sql'),
        ('x-sh', 'bash'),
        ('shellscript', 'bash'),
    ):
        if token in mtype:
            return lang
    return 'text'


class DescriptionPreview(NamedTuple):
    name: str
    markdown: str
    text: str


def _binary_description(title, row, res):
    size_b = res.get('bytes', 0)
    mtype = row.get('media_type') or res.get('media_type') or 'application/octet-stream'
    sha = res.get('sha256') or ''
    err = res.get('error') or tr(
        '该文件为二进制内容，终端内不做原始字节直接渲染。',
        'Binary payload; raw bytes are not rendered directly in the terminal.',
    )
    summary_lines = [
        f'### {title}',
        '',
        tr(
            f'- 类型：`{mtype}`（二进制文件，{size_b} 字节）',
            f'- Type: `{mtype}` (binary file, {size_b} bytes)',
        ),
    ]
    if sha:
        summary_lines.append(f'- SHA-256: `{sha}`')
    summary_lines.extend([
        '',
        err,
        '',
        tr('提示：可按 `x` 将说明导出到工作区查看。', 'Tip: press `x` to export metadata to workspace.'),
    ])
    md_body = '\n'.join(summary_lines)
    return DescriptionPreview(description_name(title), md_body, md_body)


def description_name(title):
    stem = PurePosixPath(title.replace('\\', '/')).stem
    return f'description-{stem}.md'


def is_description(preview, block):
    if preview is not None:
        return isinstance(preview, DescriptionPreview)
    return bool(block and 'raw_record' not in block and block.get('artifacts'))


def selected_transfer(preview, block, task_id):
    """Use one payload for both actions, even when the viewport has not repainted yet."""
    if preview is not None:
        return preview[0], preview[2]
    if not block or block.get('key') == 'preview':
        return None, None
    if 'raw_record' in block:
        return None, record_text(block['raw_record'], task_id)
    name = None
    if block.get('artifacts'):
        item = block['artifacts'][0]
        if item.get('task_id', task_id) != task_id:
            return None, None
        name = description_name(item.get('name') or 'record')
    return name, block.get('markdown', '')


def _text_preview(title, content, mtype):
    if not content:
        return f'### {title}\n\n' + tr('（空文件，0 字节）', '(Empty file, 0 bytes)')
    preview = content[:MAX_ARTIFACT_PREVIEW_CHARS]
    if mtype != 'text/markdown' and not title.lower().endswith(('.md', '.markdown')):
        longest = max((len(m[0]) for m in re.finditer(r'`+', preview)), default=0)
        fence = '`' * max(3, longest + 1)
        lang = _infer_artifact_fence_lang(title, mtype)
        preview = f'{fence}{lang}\n{preview}\n{fence}'
    if len(content) > MAX_ARTIFACT_PREVIEW_CHARS:
        preview += tr(
            f'\n\n---\n*预览已截断至前 {MAX_ARTIFACT_PREVIEW_CHARS:,} 字符。按 x 导出已保存的全部 {len(content):,} 字符。*',
            f'\n\n---\n*Preview limited to {MAX_ARTIFACT_PREVIEW_CHARS:,} characters. Press x to export all {len(content):,} recorded characters.*',
        )
    return f'### {title}\n\n{preview}'


def document_preview(row, result):
    title = row.get('name') or row['reference']
    if isinstance(result, dict) and result.get('binary'):
        return _binary_description(title, row, result)
    fields = result if isinstance(result, dict) else {'text': result}
    content = fields.get('text', fields.get('content'))
    if not isinstance(content, str):
        raise ValueError(fields.get('error') or tr('没有可预览的文本。', 'Text unavailable.'))
    media = row.get('media_type') or fields.get('media_type') or ''
    return title, _text_preview(title, content, media), content


def _stage_rows(deliveries, agents, task_id):
    # A retry can change authors. Resolve the recorded session, never the current selection.
    owners = defaultdict(set)
    for agent in agents:
        for work in agent.get('work_orders', ()):
            for session in filter(None, work.get('session_ids') or ()):
                owners[session].add(agent['agent_id'])
    for row in deliveries:
        if not isinstance(row, dict) or row.get('task_id', task_id) != task_id:
            continue
        author_ids = owners.get(row.get('session_id'), set())
        author = next(iter(author_ids)) if len(author_ids) == 1 else None
        for artifact in row.get('artifacts') or ():
            if isinstance(artifact, dict) and artifact.get('task_id', task_id) == task_id:
                yield _stage_block(row, artifact, author, task_id)


def _stage_block(row, art, author, task_id):
    title = row.get('title') or row.get('expert_id') or tr('阶段材料', 'Stage Deliverable')
    delivery = row.get('delivery_id') or ''
    scope = row.get('publication_scope')
    scope_tag = (
        tr('已跑通攻击链（待 PoC 固化与双审）', 'Verified attack chain (pending PoC & dual review)')
        if scope == 'accepted_stage_chain_unverified_poc'
        else (
            tr('受限快照（非最终结论）', 'Blocked snapshot (not a finding)')
            if scope == 'limited_report'
            else tr('阶段已接纳材料', 'Accepted stage deliverable')
        )
    )
    ref = art.get('artifact_ref')
    name = art.get('relative_path') or ref or tr('未命名文件', 'Unnamed file')
    path = art.get('path')
    text = f'★ **{title}** ({scope_tag}) · `{name}`'
    if path:
        text += tr(f'\n  本机路径：`{path}`', f'\n  Local path: `{path}`')
    if not author or not ref:
        text += tr('\n\n无法确认文件归属或引用，仅显示说明。', '\n\nOwner or reference unavailable. Description only.')
    return {
        'key': f'stage:{delivery}:{ref or name}',
        'markdown': text,
        'artifacts': [{
            'reference': ref,
            'name': f'{delivery}-{name}' if delivery else name,
            'media_type': art.get('media_type'),
            'status': 'accepted',
            'agent_id': author,
            'task_id': task_id,
        }],
        'expandable': False,
    }


def member_timeline(agent, entries, expanded, agents, task_id):
    # Navigation can change before the next repaint. Bind each link to the rendered member.
    blocks = timeline_blocks(_task_member(agent, task_id), entries, expanded, agents=agents)
    owner = {'task_id': agent.get('task_id', task_id), 'agent_id': agent['agent_id']}
    for block in blocks:
        if block.get('artifacts'):
            block['artifacts'] = [{**item, **owner} for item in block['artifacts']]
    return blocks


def _member_documents(agent, entries, agents):
    for work in agent.get('work_orders', ()):
        for item in work.get('artifacts', ()):
            yield {
                'reference': item.get('artifact_ref'), 'name': item.get('relative_path'),
                'media_type': item.get('media_type'), 'status': 'accepted',
            }
    for block in timeline_blocks(agent, entries, (), agents=agents):
        if block.get('kind') == 'artifact':
            yield from block.get('artifacts', ())
    for item in agent.get('evidence_references', ()):
        ref = item.get('reference')
        source = item.get('source') or tr('证据记录', 'evidence')
        yield {'reference': ref, 'name': f'{ref} ({source})', 'status': 'evidence', 'source': source}


def _member_blocks(agent, entries, agents, task_id):
    aid = agent['agent_id']
    label = agent.get('label') or agent.get('expert_id') or aid
    stages = {
        'accepted': tr('已接纳产物', 'Accepted artifact'),
        'submitted': tr('已提交产物', 'Submitted artifact'),
        'staged': tr('暂存产物', 'Staged artifact'),
    }
    seen = set()
    for doc in _member_documents(agent, entries, agents):
        ref = doc.get('reference')
        kind = 'ev' if doc.get('status') == 'evidence' else 'art'
        if not ref or (kind, ref) in seen:
            continue
        seen.add((kind, ref))
        name = doc.get('name') or ref
        if kind == 'ev':
            source = doc['source']
            stage = tr(f'原始证据（{source}）', f'Raw evidence ({source})')
        else:
            stage = stages.get(doc.get('status'), tr('产物', 'Artifact'))
        yield {
            'key': f'{kind}:{aid}:{ref}',
            'markdown': f'**{label}** · {stage} · `{ref if kind == "ev" else name}`',
            'artifacts': [{**doc, 'agent_id': aid, 'task_id': task_id, 'name': name}],
            'expandable': False,
        }


def document_blocks(agents, entries, state, task_id):
    if state.get('task_id', task_id) != task_id:
        return [{'key': 'stale', 'markdown': tr('正在更新当前任务的文件列表。', 'Refreshing the task file list.')}]
    agents = [_task_member(a, task_id) for a in agents if a.get('task_id', task_id) == task_id]
    by_agent = defaultdict(list)
    for entry in entries:
        if entry.agent_id and getattr(entry, 'task_id', task_id) == task_id:
            by_agent[entry.agent_id].append(entry)
    blocks = list(_stage_rows(state.get('stage_deliveries') or (), agents, task_id))
    for agent in agents:
        if agent.get('role') != 'lead':
            blocks.extend(_member_blocks(agent, by_agent[agent['agent_id']], agents, task_id))
    return blocks or [{'key': 'no_art', 'markdown': tr(
        '暂未生成可读取的产物文件或原始证据。',
        'No readable artifacts or raw evidence generated yet.',
    )}]


def _task_member(agent, task_id):
    def current(rows):
        return [row for row in rows or () if row.get('task_id', task_id) == task_id]

    works = [
        {**work, 'artifacts': current(work.get('artifacts', ()))}
        for work in current(agent.get('work_orders', ()))
    ]
    return {**agent, 'work_orders': works, 'evidence_references': current(agent.get('evidence_references', ()))}


def clipboard_fallback(payload, write_osc52):
    # A terminal write has no portable acknowledgement from the system clipboard.
    raw_bytes = payload.encode('utf-8')
    if len(raw_bytes) > 74_000:
        return tr(
            '内容超过 74KB 终端剪贴板上限，请按 x 安全导出到工作区文件。',
            'Payload exceeds 74KB OSC 52 terminal limit; press x to export to workspace.',
        )
    encoded = base64.b64encode(raw_bytes).decode('ascii')
    seq = f'\x1b]52;c;{encoded}\x07'
    if os.environ.get('TMUX'):
        seq = f'\x1bPtmux;\x1b{seq}\x1b\\'
    write_osc52(seq)
    return tr(
        '已发送终端 OSC 52 剪贴板序列（未收到系统回执确认；大段内容也可按 z 全宽框选或按 x 导出）。',
        'Sent OSC 52 clipboard sequence to terminal (unconfirmed; press z for Copy-Safe zoom or x to export).',
    )
