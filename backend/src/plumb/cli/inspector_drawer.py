"""In-process Alt-Screen Inspector Drawer sharing the main Event Loop and bottom Composer.

Replaces legacy standalone full-screen Applications (ExpertReader, PinnedConversation, QueuedReader):
- 4-section left navigation tree: Experts / Artifacts & 0-Day / Settlement & Report / Trace.
- O(viewport) true virtual row slicing (eliminating '\\n' * start padding).
- Line-level '/' / 'n' / 'N' search across single-block reports, traces, and multi-lang code previews.
- Off-thread pre-rendered Markdown/Pygments cache so asyncio render ticks stay strictly O(1) slice-only.
- Dynamic SGR 1006 mouse wheel & click support only while Drawer is open.
- Honest clipboard transfer (verified local clipboard via expert_transfer.copy_record; transparent
  OSC 52 fallback whenever local clipboard tools are unavailable or remote).
- Single-press Esc deterministic return to Inline mode (unwinds search -> zoom -> preview -> close).
"""

from functools import partial
import time

from plumb.cli.delivery_display import publication_text
from plumb.cli.expert_projection import expert_rows
from plumb.cli.expert_transfer import copy_record, export_record
from plumb.cli.i18n import current_lang, tr
from plumb.cli.inspector_documents import (
    MAX_ARTIFACT_PREVIEW_CHARS,
    DescriptionPreview,
    clipboard_fallback,
    document_blocks,
    document_preview,
    is_description,
    member_timeline,
    selected_transfer,
)
from plumb.cli.inspector_viewport import VirtualViewport, navigation_lines
from plumb.cli.markdown_ft import FragmentLine, cell_width, clip_cells
from plumb.cli.terminal_render import report_text
from plumb.cli.trace_display import trace_text
from plumb.cli.usage_display import dialogue_usage_text
from plumb.cli.view_model import ResearchViewModel

SECTIONS = (
    ('experts', '全部专家'),
    ('artifacts', '产物与证据'),
    ('report', '结算与完整报告'),
    ('trace', '耗时与调用链'),
)

SECTIONS_EN = {
    'experts': 'Experts',
    'artifacts': '0-Day & Artifacts',
    'report': 'Report & Settlement',
    'trace': 'Trace & Timings',
}


def localized_sections() -> tuple[tuple[str, str], ...]:
    if current_lang() == 'en':
        return tuple((key, SECTIONS_EN[key]) for key, _zh in SECTIONS)
    return SECTIONS


def _controller_state_version(controller) -> int:
    sv = getattr(controller, 'state_version', None)
    if sv is not None:
        return int(sv)
    return int(getattr(controller, 'poll_version', 0))


class InspectorDrawerState:
    """Unified state for the In-Process Alt-Screen Inspector Drawer."""

    def __init__(self, controller):
        self.controller = controller
        self.open: bool = False
        self.section: str = 'experts'
        self.focus_pane: str = 'nav'  # 'nav' | 'detail' | 'composer'
        self.selected_agent_id: str | None = None
        self.expert_index: int = 0
        self.expanded_keys: dict[str, set[str]] = {}
        self.viewport = VirtualViewport()
        self.searching: bool = False
        self.search_query: str = ''
        self.status_message: str = ''
        self._document_request = None
        self.artifact_preview: tuple[str, str, str] | None = None  # (title, markdown_body, raw_text)
        self._expert_rows: list[dict] = []
        self._nav_targets: list[tuple[str, object]] = []
        self._pending_artifact_focus: tuple[str | None, str | None] | None = None
        self._refresh_cache_key = None
        self._last_detail_width: int = 72
        self._async_mode: bool = False
        self._async_loading_key: tuple | None = None
        self._async_report_cache: tuple[tuple, list[dict]] | None = None
        self._async_trace_cache: tuple[tuple, list[dict]] | None = None
        self.zoom_copy_safe: bool = False

    def toggle_zoom_copy_safe(self) -> bool:
        self.zoom_copy_safe = not self.zoom_copy_safe
        self.viewport.zoom_copy_safe = self.zoom_copy_safe
        if self.zoom_copy_safe:
            self.focus_pane = 'detail'
            self.status_message = '__zoom_copy_safe__'
        else:
            self.status_message = ''
        self._refresh_cache_key = None
        return self.zoom_copy_safe

    def select_agent_by_id(self, agent_id: str) -> bool:
        for idx, row in enumerate(self._expert_rows):
            if row.get('agent_id') == agent_id:
                self.section = 'experts'
                self.expert_index = idx
                self.selected_agent_id = agent_id
                self._clear_document()
                self.focus_pane = 'detail'
                self.viewport.following = True
                self._refresh_cache_key = None
                return True
        return False

    def open_drawer(self, *, section: str = 'experts', agent_id: str | None = None) -> None:
        self.open = True
        setattr(self.controller, '_inspector_open', True)
        setattr(self.controller, '_history_attempted_key', None)
        self.section = section if section in dict(SECTIONS) else 'experts'
        self._clear_document()
        self.searching = False
        self.status_message = ''
        if agent_id:
            self.selected_agent_id = agent_id
            self.focus_pane = 'detail'
        elif self.zoom_copy_safe:
            self.focus_pane = 'detail'
        else:
            self.focus_pane = 'nav' if self.section == 'experts' else 'detail'

    def close_drawer(self) -> None:
        self.open = False
        setattr(self.controller, '_inspector_open', False)
        self.searching = False
        self._clear_document()
        self.status_message = ''
        self.zoom_copy_safe = False
        self.viewport.zoom_copy_safe = False

    def reset(self) -> None:
        self.close_drawer()
        self.selected_agent_id = None
        self.expert_index = 0
        self.expanded_keys.clear()
        self.viewport = VirtualViewport()
        self._expert_rows = []
        self._nav_targets = []
        self._pending_artifact_focus = None
        self._refresh_cache_key = None
        self._async_loading_key = None
        self._async_report_cache = None
        self._async_trace_cache = None

    def handle_escape(self) -> str:
        """Deterministic single-Esc rule: search -> zoom -> preview -> close drawer."""
        if self.searching:
            self.searching = False
            return 'search_closed'
        if self.zoom_copy_safe:
            self.toggle_zoom_copy_safe()
            return 'zoom_closed'
        if self.artifact_preview is not None:
            self._clear_document()
            return 'preview_closed'
        self.close_drawer()
        return 'drawer_closed'

    def cycle_focus(self, *, reverse: bool = False) -> str:
        """Cycle focus across currently visible panes ONLY (never focus hidden 'nav' during zoom!)."""
        order = ('detail', 'composer') if self.zoom_copy_safe else ('nav', 'detail', 'composer')
        if self.focus_pane not in order:
            self.focus_pane = order[0]
            return self.focus_pane
        idx = order.index(self.focus_pane)
        self.focus_pane = order[(idx + (-1 if reverse else 1)) % len(order)]
        return self.focus_pane

    def select_section(self, section: str) -> None:
        if section in dict(SECTIONS):
            self.section = section
            self._clear_document()
            self.status_message = ''
            self.viewport.following = section == 'experts'
            self.viewport.scroll_top = 0
            self.viewport.cursor = 0

    def move_nav(self, delta: int) -> None:
        self.status_message = ''
        if delta == 0:
            return
        keys = [row[0] for row in SECTIONS]
        if delta > 0:
            if self.section == 'experts' and self._expert_rows:
                if self.expert_index + delta < len(self._expert_rows):
                    self.expert_index += delta
                    self.selected_agent_id = self._expert_rows[self.expert_index]['agent_id']
                    self._clear_document()
                    self.viewport.following = True
                    return
                self.select_section('artifacts')
                return
            idx = keys.index(self.section)
            next_sec = keys[(idx + 1) % len(keys)]
            self.select_section(next_sec)
            if next_sec == 'experts' and self._expert_rows:
                self.expert_index = 0
                self.selected_agent_id = self._expert_rows[0]['agent_id']
            return

        # delta < 0
        if self.section == 'experts' and self._expert_rows:
            if self.expert_index + delta >= 0:
                self.expert_index += delta
                self.selected_agent_id = self._expert_rows[self.expert_index]['agent_id']
                self._clear_document()
                self.viewport.following = True
                return
            self.select_section('trace')
            return
        idx = keys.index(self.section)
        prev_sec = keys[(idx - 1) % len(keys)]
        self.select_section(prev_sec)
        if prev_sec == 'experts' and self._expert_rows:
            self.expert_index = len(self._expert_rows) - 1
            self.selected_agent_id = self._expert_rows[self.expert_index]['agent_id']

    def select_nav_row(self, row: int) -> None:
        self.status_message = ''
        if 0 <= row < len(self._nav_targets):
            kind, target = self._nav_targets[row]
            if kind == 'section':
                self.select_section(str(target))
            elif kind == 'expert' and isinstance(target, int) and 0 <= target < len(self._expert_rows):
                self.section = 'experts'
                self.expert_index = target
                self.selected_agent_id = self._expert_rows[target]['agent_id']
                self._clear_document()
                self.viewport.following = True

    def activate_current(self) -> None:
        self.status_message = ''
        if self.focus_pane == 'nav':
            self.focus_pane = 'detail'
            return
        if self.section == 'report':
            return
        block = self.viewport.current_block
        if not block:
            return
        if block.get('expandable') and self.selected_agent_id:
            self.viewport.following = False
            bucket = self.expanded_keys.setdefault(self.selected_agent_id, set())
            bucket.symmetric_difference_update({block['key']})
        elif block.get('artifacts'):
            items = block['artifacts']
            if len(items) == 1:
                self.open_artifact(items[0])
            else:
                first_ref = items[0].get('reference')
                owner = items[0].get('agent_id')
                self.select_section('artifacts')
                self._pending_artifact_focus = (owner, first_ref)
                self._refresh_cache_key = None
                self.status_message = tr(
                    f'已展开 {len(items)} 项产物与证据，按 ↑↓ 选择后回车阅读全文。',
                    f'Expanded {len(items)} artifacts & evidence items; select with ↑↓ and press Enter to open.',
                )

    def _clear_document(self):
        self._document_request = None
        self.artifact_preview = None

    def prepare_artifact_read(self, row):
        # Capture the owner before queueing the read. A second selection cancels the first.
        self._clear_document()
        request = {'task_id': self.controller.task_id, **row}
        self._document_request = request
        return partial(self._read_artifact, request)

    def open_artifact(self, row: dict) -> None:
        self.prepare_artifact_read(row)()

    def _read_artifact(self, row: dict) -> None:
        if self._document_request is not row:
            return
        owner_agent_id = row.get('agent_id')
        task_id = self.controller.task_id
        if not task_id or row['task_id'] != task_id or not owner_agent_id or not row.get('reference'):
            self.status_message = tr(
                '无法确认文件归属或引用，仅可导出说明。',
                'Owner or reference unavailable. Only the description can be exported.',
            )
            return
        try:
            service = self.controller.terminal._service()
            is_evidence = row.get('status') == 'evidence' or ('source' in row and 'media_type' not in row)
            read = service.agent_evidence if is_evidence else service.agent_artifact
            result = read(task_id, owner_agent_id, row['reference'])
            preview = document_preview(row, result)
            self.viewport.prerender_blocks(
                [{'key': 'preview', 'markdown': preview[1]}],
                width=max(24, self._last_detail_width),
                zoom_copy_safe=bool(self.zoom_copy_safe),
            )
            if self._document_request is not row or task_id != self.controller.task_id:
                return
            self.artifact_preview = preview
            self._refresh_cache_key = None
            self.viewport.following = False
            self.viewport.cursor = 0
            self.viewport.scroll_top = 0
            self.status_message = ''
        except Exception as error:
            if self._document_request is row and task_id == self.controller.task_id:
                self.status_message = tr(f'读取失败：{error}', f'Failed to read artifact: {error}')

    def trigger_retry_publication(self) -> None:
        try:
            self.controller.retry_publication()
            self.status_message = tr(
                '已启动严格成果发布检查，结果将在完成后显示。',
                'Started strict publication check; result will appear once complete.',
            )
        except Exception as error:
            self.status_message = tr(f'无法重试发布：{error}', f'Cannot retry publication: {error}')

    def prepare_transfer(self, *, export=False, write_osc52=None):
        # Freeze the visible selection on the UI thread, serialize large records in the worker.
        task_id, viewport = self.controller.task_id, self.viewport
        preview, block = self.artifact_preview, viewport.current_block
        if self._document_request and self._document_request['task_id'] != task_id:
            preview, block = None, None

        def transfer():
            if self.viewport is not viewport or self.controller.task_id != task_id:
                return ''
            name, payload = selected_transfer(preview, block, task_id)
            if self.viewport is not viewport or self.controller.task_id != task_id:
                return ''
            if export:
                message = self._export(name, payload, is_description(preview, block))
            else:
                message = self._copy(payload, write_osc52)
            if self.viewport is viewport and self.controller.task_id == task_id:
                self.status_message = message
            return message

        return transfer

    def copy_selected(self, *, write_osc52=None) -> str:
        return self.prepare_transfer(write_osc52=write_osc52)()

    def export_selected(self) -> str:
        return self.prepare_transfer(export=True)()

    @staticmethod
    def _copy(payload, write_osc52):
        if payload is None:
            return tr('当前选中行没有可复制的内容。', 'Nothing selectable to copy on current line.')
        try:
            copy_record(payload)
            return tr('已确认写入本机剪贴板。', 'Copied to local system clipboard.')
        except ValueError as error:
            return clipboard_fallback(payload, write_osc52) if write_osc52 else str(error)

    def _export(self, name, payload, description):
        if payload is None:
            return tr('当前没有可导出的记录。', 'No record selected to export.')
        try:
            workspace = self.controller.terminal.args.workspace
            path = export_record(payload, workspace, suggested_name=name)
            if description:
                return tr(f'已导出文件说明到 {path}', f'Exported description to {path}')
            return tr(f'已安全导出到 {path}', f'Exported safely to {path}')
        except Exception as error:
            return tr(f'导出失败：{error}', f'Export failed: {error}')

    def needs_background_load(self) -> tuple | None:
        if not self.open:
            return None
        if self.viewport._pending_async_blocks:
            first_key, _md, inner = self.viewport._pending_async_blocks[0]
            return ('prerender', first_key, inner, len(self.viewport._pending_async_blocks))
        if self.artifact_preview is not None:
            return None
        task_id = getattr(self.controller, 'task_id', None)
        conv = getattr(self.controller, 'conversation', None)
        conv_id = conv.get('conversation_id') if isinstance(conv, dict) else None
        state_ver = _controller_state_version(self.controller)
        lang = current_lang()
        if self.section == 'report':
            if not task_id and not conv_id:
                return None
            cache_id = task_id or f'__conv__:{conv_id}'
            sig = (cache_id, state_ver, lang)
            rep_err_due = (
                self._async_report_cache is not None
                and any(isinstance(b, dict) and b.get('key') == 'rep_err' for b in (self._async_report_cache[1] or ()))
                and time.monotonic() >= float(getattr(self, '_async_report_err_retry_at', 0.0) or 0.0)
            )
            if (
                rep_err_due
                or self._async_report_cache is None
                or self._async_report_cache[0][:2] != (cache_id, state_ver)
                or (len(self._async_report_cache[0]) >= 3 and self._async_report_cache[0][2] != lang)
            ):
                # Preserve exact 4-tuple signature ('report', task_id, conv_id, state_ver) for compatibility!
                return ('report', task_id, conv_id, state_ver)
            return None
        if not task_id:
            return None
        has_unhydrated = getattr(self.controller, 'has_unhydrated_streams', None)
        hydrate_due = time.monotonic() >= float(getattr(self.controller, '_hydrate_retry_after', 0.0) or 0.0)
        if self.section == 'experts' and hydrate_due and callable(has_unhydrated):
            aid = self.selected_agent_id
            if aid and has_unhydrated(aid):
                return ('hydrate_expert', task_id, aid)
        elif self.section == 'artifacts' and hydrate_due and callable(has_unhydrated):
            if has_unhydrated(None):
                return ('hydrate_all', task_id)
        needs_hist = getattr(self.controller, 'needs_agent_history', None)
        if self.section in ('experts', 'artifacts') and callable(needs_hist) and needs_hist():
            return ('hydrate_history', task_id)
        if self.section == 'trace':
            sig = (task_id, state_ver, lang)
            trace_err_due = (
                self._async_trace_cache is not None
                and any(isinstance(b, dict) and b.get('key') == 'trace_err' for b in (self._async_trace_cache[1] or ()))
                and time.monotonic() >= float(getattr(self, '_async_trace_err_retry_at', 0.0) or 0.0)
            )
            if (
                trace_err_due
                or self._async_trace_cache is None
                or self._async_trace_cache[0][:2] != (task_id, state_ver)
                or (len(self._async_trace_cache[0]) >= 3 and self._async_trace_cache[0][2] != lang)
            ):
                return ('trace', task_id, state_ver)
        return None

    def _ensure_controller_history(self, task_id: str) -> None:
        from plumb.contracts.callable_compat import supports_kwarg

        ensure_hist = getattr(self.controller, 'ensure_agent_history', None)
        if not callable(ensure_hist):
            return
        if supports_kwarg(ensure_hist, 'expected_task_id'):
            ensure_hist(expected_task_id=task_id)
        else:
            ensure_hist()

    def preload_in_background(self, req: tuple) -> None:
        from plumb.contracts.callable_compat import supports_kwarg

        kind = req[0]
        hydrate = getattr(self.controller, 'hydrate_agent_streams', None)
        width = max(24, self._last_detail_width)
        pre_gen = getattr(self.controller, '_conversation_generation', 0)
        zoom_flag = bool(self.zoom_copy_safe)
        if kind == 'prerender':
            vp = self.viewport
            pending = list(vp._pending_async_blocks)
            blocks = [{'key': k, 'markdown': md} for k, md, _inner in pending]
            vp.prerender_blocks(blocks, width=width, zoom_copy_safe=zoom_flag)
            del vp._pending_async_blocks[:len(pending)]
        elif kind == 'hydrate_history':
            self._ensure_controller_history(req[1])
        elif kind in ('hydrate_expert', 'hydrate_all') and callable(hydrate):
            self._ensure_controller_history(req[1])
            target = req[2] if kind == 'hydrate_expert' else None
            if supports_kwarg(hydrate, 'expected_task_id'):
                hydrate(target, expected_task_id=req[1])
            else:
                hydrate(target)
        elif kind == 'report':
            _, task_id, conv_id, state_ver = req if len(req) == 4 else (
                req[0], req[1], (getattr(self.controller, 'conversation', None) or {}).get('conversation_id'), req[2],
            )
            lang = current_lang()
            blocks = self._compute_report_blocks(task_id)
            self.viewport.prerender_blocks(blocks, width=width, zoom_copy_safe=zoom_flag)
            cur_conv_id = (getattr(self.controller, 'conversation', None) or {}).get('conversation_id')
            if (
                getattr(self.controller, '_conversation_generation', 0) == pre_gen
                and getattr(self.controller, 'task_id', None) == task_id
                and cur_conv_id == conv_id
            ):
                has_err = any(isinstance(b, dict) and b.get('key') == 'rep_err' for b in blocks)
                self._async_report_err_retry_at = (time.monotonic() + 1.0) if has_err else 0.0
                self._async_report_cache = (((task_id or f'__conv__:{conv_id}'), state_ver, lang), blocks)
        elif kind == 'trace':
            _, task_id, state_ver = req
            lang = current_lang()
            blocks = self._compute_trace_blocks(task_id)
            self.viewport.prerender_blocks(blocks, width=width, zoom_copy_safe=zoom_flag)
            if (
                getattr(self.controller, '_conversation_generation', 0) == pre_gen
                and getattr(self.controller, 'task_id', None) == task_id
            ):
                has_err = any(isinstance(b, dict) and b.get('key') == 'trace_err' for b in blocks)
                self._async_trace_err_retry_at = (time.monotonic() + 1.0) if has_err else 0.0
                self._async_trace_cache = ((task_id, state_ver, lang), blocks)
        self._refresh_cache_key = None

    def _compute_report_blocks(self, task_id: str | None) -> list[dict]:
        try:
            service = self.controller.terminal._service()
            conv = getattr(self.controller, 'conversation', None)
            usage_section = ''
            if isinstance(conv, dict) and conv.get('conversation_id') and hasattr(service, 'conversation_usage'):
                try:
                    view = service.conversation_usage(conv['conversation_id'])
                    usage_section = dialogue_usage_text(view.get('usage') or {})
                except Exception:
                    usage_section = ''
            if not task_id:
                if usage_section:
                    return [{'key': 'conv_usage', 'markdown': usage_section}]
                return [{'key': 'no_rep', 'markdown': tr('当前会话尚未关联研究任务。', 'No research task bound to this conversation yet.')}]
            from plumb.contracts.callable_compat import supports_kwarg

            if supports_kwarg(service.report, 'materialize_packages'):
                rep = service.report(task_id, materialize_packages=False)
            else:
                rep = service.report(task_id)
            body = report_text(rep)
            pub = publication_text(rep.get('publication'))
            if pub:
                body += '\n\n' + pub
            if usage_section:
                body += '\n\n---\n' + usage_section
            body += '\n\n---\n' + tr(
                '提示：按 `r` 键可重新检查严格成果发布（不影响研究状态）；按 `z` 可全宽纯净复制。',
                'Tip: press `r` to re-check strict publication; press `z` for full-width Copy-Safe selection.',
            )
            return [{'key': 'report', 'markdown': body}]
        except Exception as error:
            return [{'key': 'rep_err', 'markdown': tr(f'报告读取失败：{error}', f'Failed to load report: {error}')}]

    def _compute_trace_blocks(self, task_id: str) -> list[dict]:
        try:
            body = trace_text(self.controller.terminal._service().trace(task_id))
            return [{'key': 'trace', 'markdown': body}]
        except Exception as error:
            return [{'key': 'trace_err', 'markdown': tr(f'调用链读取失败：{error}', f'Failed to load trace: {error}')}]

    def refresh(self, *, detail_width: int, force: bool = False) -> None:
        self._last_detail_width = max(24, int(detail_width))
        task_id = getattr(self.controller, 'task_id', None)
        if self._document_request and self._document_request['task_id'] != task_id:
            self._clear_document()
        state_ver = _controller_state_version(self.controller)
        lang = current_lang()
        transcript = getattr(self.controller, 'transcript', None)
        raw_rev = getattr(transcript, 'revision', 0) if transcript is not None else 0
        # Isolate cache key per selected expert & section so chat streaming never thrashes report/trace/AST!
        if self.artifact_preview is not None or self.section in ('report', 'trace'):
            rev = 0
        elif self.section == 'experts' and self.selected_agent_id and hasattr(transcript, 'agent_revision'):
            rev = transcript.agent_revision(self.selected_agent_id)
        else:
            rev = raw_rev
        expanded_sig = tuple(sorted(self.expanded_keys.get(self.selected_agent_id or '', ())))
        preview_sig = (self.artifact_preview[0], len(self.artifact_preview[1])) if self.artifact_preview else None
        loading_sig = self._async_loading_key
        cache_key = (
            task_id,
            self.section,
            self.selected_agent_id,
            self.expert_index,
            state_ver,
            lang,
            rev,
            detail_width,
            self.zoom_copy_safe,
            expanded_sig,
            preview_sig,
            loading_sig,
        )
        if not force and cache_key == self._refresh_cache_key:
            return

        agents = list(getattr(self.controller, 'agents', ()) or ())
        state = self.controller.state if isinstance(self.controller.state, dict) else {}
        raw_rows = expert_rows(agents, state=state, include_progress=False, transcript=transcript)

        def _nav_priority(row: dict) -> int:
            st = row.get('status') or ''
            if st in ('external_input', 'blocked', 'failed', 'format_blocked', 'cleanup_pending'):
                return 0
            if st in ('running', 'review_running', 'format_repair_running', 'rework'):
                return 1
            if st in ('waiting', 'reviewing', 'startup_retry', 'provider_retry', 'storage_retry', 'settlement_busy_pending', 'halted'):
                return 2
            return 3

        # Stable sort puts urgent/active specialists above completed ones while preserving original dispatch order within each group
        self._expert_rows = [
            row for _prio, _idx, row in sorted(
                ((_nav_priority(r), idx, r) for idx, r in enumerate(raw_rows)),
                key=lambda item: (item[0], item[1]),
            )
        ]
        if self._expert_rows:
            if self.selected_agent_id:
                idx = next((i for i, r in enumerate(self._expert_rows) if r['agent_id'] == self.selected_agent_id), None)
                self.expert_index = idx if idx is not None else min(self.expert_index, len(self._expert_rows) - 1)
            self.selected_agent_id = self._expert_rows[self.expert_index]['agent_id']
        else:
            self.selected_agent_id = None
            self.expert_index = 0

        entries = (
            transcript.visible(agent_id=self.selected_agent_id)
            if (transcript is not None and self.section == 'experts' and self.selected_agent_id)
            else (transcript.visible(details=True) if (transcript is not None and self.section == 'artifacts') else ())
        )
        blocks = self._build_detail_blocks(agents, entries, state)
        self.viewport.zoom_copy_safe = self.zoom_copy_safe
        self.viewport.set_blocks(
            blocks,
            width=max(24, detail_width),
            async_nonblocking=self._async_mode,
        )
        if self._pending_artifact_focus is not None and self.section == 'artifacts':
            focus_owner, focus_ref = self._pending_artifact_focus
            self._pending_artifact_focus = None
            for key, start, _end in self.viewport.block_spans:
                blk = self.viewport.blocks_by_key.get(key) or {}
                arts = blk.get('artifacts') or ()
                if arts and arts[0].get('agent_id') == focus_owner and (
                    not focus_ref or arts[0].get('reference') == focus_ref
                ):
                    self.viewport.following = False
                    self.viewport.cursor = start
                    break
        effective_rev = (
            0 if (self.artifact_preview is not None or self.section in ('report', 'trace'))
            else (
                transcript.agent_revision(self.selected_agent_id)
                if (self.section == 'experts' and self.selected_agent_id and hasattr(transcript, 'agent_revision'))
                else raw_rev
            )
        )
        self._refresh_cache_key = (
            task_id,
            self.section,
            self.selected_agent_id,
            self.expert_index,
            state_ver,
            lang,
            effective_rev,
            detail_width,
            self.zoom_copy_safe,
            expanded_sig,
            preview_sig,
            self._async_loading_key,
        )

    def _build_detail_blocks(self, agents, entries, state) -> list[dict]:
        if self.artifact_preview is not None:
            _title, md_body, _raw = self.artifact_preview
            return [{'key': 'preview', 'markdown': md_body, 'expandable': False}]
        if self.section == 'experts':
            if not self._async_mode and callable(getattr(self.controller, 'needs_agent_history', None)):
                if self.controller.needs_agent_history():
                    self.controller.ensure_agent_history()
                    agents = list(getattr(self.controller, 'agents', ()) or ())
            agent = next((row for row in agents if row.get('agent_id') == self.selected_agent_id), None)
            if agent is None:
                return [{'key': 'empty', 'markdown': tr(
                    '还没有派出专家；启动研究后可在此查看每位专家的详细步骤与证据。',
                    'No specialists dispatched yet; start a task to inspect live reasoning & evidence.',
                )}]
            has_unhydrated = getattr(self.controller, 'has_unhydrated_streams', None)
            if callable(has_unhydrated) and has_unhydrated(agent['agent_id']):
                if self._async_mode:
                    return [{'key': 'loading_exp', 'markdown': tr(
                        '正在后台加载该专家的历史执行流与证据…',
                        'Loading historical execution stream & evidence in background…',
                    )}]
                self.controller.hydrate_agent_streams(agent['agent_id'])
                transcript = getattr(self.controller, 'transcript', None)
                entries = transcript.visible(details=True) if transcript is not None else entries
            expanded = self.expanded_keys.get(agent['agent_id'], set())
            own_entries = [e for e in entries if e.agent_id == agent['agent_id']]
            return member_timeline(agent, own_entries, expanded, agents, self.controller.task_id)
        if self.section == 'artifacts':
            if not self._async_mode and callable(getattr(self.controller, 'needs_agent_history', None)):
                if self.controller.needs_agent_history():
                    self.controller.ensure_agent_history()
                    agents = list(getattr(self.controller, 'agents', ()) or ())
            has_unhydrated = getattr(self.controller, 'has_unhydrated_streams', None)
            if callable(has_unhydrated) and has_unhydrated(None) and not self._async_mode:
                self.controller.hydrate_agent_streams(None)
                transcript = getattr(self.controller, 'transcript', None)
                entries = transcript.visible(details=True) if transcript is not None else entries
            return document_blocks(agents, entries, state, self.controller.task_id)
        state_ver = _controller_state_version(self.controller)
        lang = current_lang()
        if self.section == 'report':
            task_id = self.controller.task_id
            conv = getattr(self.controller, 'conversation', None)
            conv_id = conv.get('conversation_id') if isinstance(conv, dict) else None
            if not task_id and not conv_id:
                return [{'key': 'no_rep', 'markdown': tr('当前会话尚未关联研究任务。', 'No research task bound to this conversation yet.')}]
            cache_id = task_id or f'__conv__:{conv_id}'
            if (
                self._async_report_cache is not None
                and self._async_report_cache[0][0] == cache_id
                and self._async_report_cache[0][2] == lang
            ):
                if self._async_report_cache[0] == (cache_id, state_ver, lang) or self._async_mode:
                    return self._async_report_cache[1]
            if self._async_mode:
                return [{'key': 'loading_rep', 'markdown': tr('正在后台生成结算与报告视图…', 'Loading settlement & report view in background…')}]
            blocks = self._compute_report_blocks(task_id)
            self._async_report_cache = ((cache_id, state_ver, lang), blocks)
            return blocks
        # Trace section
        task_id = self.controller.task_id
        if not task_id:
            return [{'key': 'no_trace', 'markdown': tr('当前会话尚无任务调用链路记录。', 'No call-chain trace recorded for this conversation yet.')}]
        if (
            self._async_trace_cache is not None
            and self._async_trace_cache[0][0] == task_id
            and self._async_trace_cache[0][2] == lang
        ):
            if self._async_trace_cache[0] == (task_id, state_ver, lang) or self._async_mode:
                return self._async_trace_cache[1]
        if self._async_mode:
            return [{'key': 'loading_trace', 'markdown': tr('正在后台加载耗时与调用链视图…', 'Loading trace & timings view in background…')}]
        blocks = self._compute_trace_blocks(task_id)
        self._async_trace_cache = ((task_id, state_ver, lang), blocks)
        return blocks

    def render_nav_lines(self, width: int, rows: int) -> list[FragmentLine]:
        lines, self._nav_targets = navigation_lines(
            localized_sections(), self.section, self.focus_pane, self._expert_rows, self.expert_index,
            width=width, rows=rows,
        )
        return lines

    def render_header_line(self, vm: ResearchViewModel, width: int) -> FragmentLine:
        del vm
        cols = max(40, int(width))
        task_label = f' · {self.controller.task_id}' if self.controller.task_id else ''
        left = tr(f' ◆ PLUMB 详细检视台{task_label} ', f' ◆ PLUMB INSPECTOR{task_label} ')
        right = tr(' Tab 切区域 · Esc/⌃O 返回对话 ', ' Tab switch pane · Esc/⌃O back ')
        fill = '━' * max(1, cols - cell_width(left) - cell_width(right) - 2)
        return [
            ('class:brand.rule', '┏━'),
            ('class:frame.title', left),
            ('class:brand.rule', fill),
            ('class:text.muted', right),
        ]

    def render_footer_hint(self, width: int) -> FragmentLine:
        if self.searching:
            return [('class:work.active', tr(
                f' 查找：/{self.search_query}  （Enter 确认 · Esc 关闭搜索）',
                f' Search: /{self.search_query}  (Enter confirm · Esc close)',
            ))]
        if self.status_message:
            msg = (
                tr(
                    '已进入全宽纯净复制模式（左栏与游标已隐藏，可直接鼠标框选代码；再按 z 或 Esc 恢复）',
                    'Full-width Copy-Safe mode active (drag-select cleanly; press z or Esc to restore)',
                )
                if self.status_message == '__zoom_copy_safe__'
                else self.status_message
            )
            return [('class:state.warn', ' ' + clip_cells(msg, max(20, width - 2)))]
        if isinstance(self.artifact_preview, DescriptionPreview):
            text = tr(' c 复制说明  x 导出说明  Esc 返回', ' c copy description  x export description  Esc back')
        elif is_description(self.artifact_preview, self.viewport.current_block):
            text = tr(
                ' ↵ 查看内容  c 复制说明  x 导出说明  Esc 返回',
                ' ↵ view content  c copy description  x export description  Esc back',
            )
        elif self.section == 'report':
            text = tr(
                ' ↑↓/j/k 浏览  z 全宽纯净复制  r 重试发布  c 复制  x 导出  Tab 切栏  Esc 返回',
                ' ↑↓/j/k scroll  z Copy-Safe zoom  r retry publish  c copy  x export  Tab pane  Esc back',
            )
        else:
            text = tr(
                ' ↑↓/j/k 浏览  1-4 槽位直达  z 全宽纯净复制  ↵ 展开/打开  a 产物  / 搜索  c 复制  x 导出  Esc 返回',
                ' ↑↓/j/k scroll  1-4 slot jump  z Copy-Safe zoom  ↵ open  a artifacts  / find  c copy  x export  Esc back',
            )
        return [('class:text.muted', clip_cells(text, max(20, width)))]
