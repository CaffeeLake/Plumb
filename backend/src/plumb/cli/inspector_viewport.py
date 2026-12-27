"""Cached text layout, scrolling and search for the inspector."""

import threading

from plumb.cli.i18n import tr
from plumb.cli.markdown_ft import FragmentLine, clip_cells, display_text, pad_cells, render_markdown_lines

LARGE_ASYNC_RENDER_CHARS = 8_000


class VirtualViewport:
    """O(viewport) true line-slicing viewport with line-level search index."""

    def __init__(self):
        self.lines: list[FragmentLine] = []
        self._line_search_index: list[str] = []
        self.block_spans: list[tuple[str, int, int]] = []
        self.blocks_by_key: dict[str, dict] = {}
        self.scroll_top: int = 0
        self.cursor: int = 0
        self.following: bool = True
        self.zoom_copy_safe: bool = False
        self._cache_lock = threading.Lock()
        self._block_render_cache: dict[tuple[str, int, int, int], list[FragmentLine]] = {}
        self._pending_async_blocks: list[tuple[str, str, int]] = []

    def prerender_blocks(
        self, blocks: list[dict], width: int, *, zoom_copy_safe: bool | None = None,
    ) -> None:
        """Pre-render Markdown/Pygments blocks on a worker thread so render ticks stay O(1)."""
        use_zoom = self.zoom_copy_safe if zoom_copy_safe is None else bool(zoom_copy_safe)
        gutter = 0 if use_zoom else 3
        inner = max(16, width - gutter)
        rendered_entries: dict[tuple[str, int, int, int], list[FragmentLine]] = {}
        for block in blocks:
            key = block['key']
            md_text = block.get('markdown', '')
            sig = (key, inner, len(md_text), hash(md_text))
            with self._cache_lock:
                existing = self._block_render_cache.get(sig)
            if existing is None:
                rendered_entries[sig] = render_markdown_lines(md_text, width=inner)
        self._cache_rendered(rendered_entries)

    def _cache_rendered(self, entries):
        if not entries:
            return
        with self._cache_lock:
            self._block_render_cache.update(entries)
            if len(self._block_render_cache) > 256:
                for old_key in list(self._block_render_cache)[:-192]:
                    self._block_render_cache.pop(old_key, None)

    def set_blocks(self, blocks: list[dict], width: int, *, async_nonblocking: bool = False) -> None:
        lines: list[FragmentLine] = []
        spans: list[tuple[str, int, int]] = []
        by_key: dict[str, dict] = {}
        gutter = 0 if self.zoom_copy_safe else 3
        inner = max(16, width - gutter)
        pending_async: list[tuple[str, str, int]] = []
        with self._cache_lock:
            cache_snapshot = dict(self._block_render_cache)
        new_cached: dict[tuple[str, int, int, int], list[FragmentLine]] = {}
        sync_chars_used = 0
        max_total_sync_chars = 3_000
        for block in blocks:
            key = block['key']
            by_key[key] = block
            start = len(lines)
            md_text = block.get('markdown', '')
            cache_sig = (key, inner, len(md_text), hash(md_text))
            rendered = cache_snapshot.get(cache_sig)
            if rendered is None:
                has_fence = '```' in md_text or '~~~' in md_text
                defer_threshold = 1_500 if has_fence else LARGE_ASYNC_RENDER_CHARS
                if async_nonblocking and (
                    len(md_text) > defer_threshold
                    or (sync_chars_used + len(md_text) > max_total_sync_chars and len(md_text) > 400)
                ):
                    pending_async.append((key, md_text, inner))
                    # Fast O(1) plain line preview while worker thread highlights AST/Pygments
                    raw_preview = display_text(md_text).splitlines()[:400]
                    rendered = [[('class:text.primary', clip_cells(ln, inner))] if ln else [] for ln in raw_preview]
                else:
                    rendered = render_markdown_lines(md_text, width=inner)
                    new_cached[cache_sig] = rendered
                    sync_chars_used += len(md_text)
            else:
                new_cached[cache_sig] = rendered
            lines.extend(rendered)
            lines.append([])
            spans.append((key, start, len(lines)))
        self._cache_rendered(new_cached)
        self._pending_async_blocks = pending_async
        self.lines = lines or [[('class:text.muted', tr('暂无记录，有新进展时会自动更新。', 'No records yet; updates stream automatically.'))]]
        self._line_search_index = [(''.join(text for _s, text in line)).casefold() for line in self.lines]
        self.block_spans = spans
        self.blocks_by_key = by_key
        max_idx = max(0, len(self.lines) - 1)
        self.cursor = max_idx if self.following else min(self.cursor, max_idx)
        self.scroll_top = min(self.scroll_top, max_idx)

    def visible_slice(self, viewport_rows: int) -> list[FragmentLine]:
        """Return strictly O(viewport_rows) lines for the visible screen window."""
        rows = max(1, int(viewport_rows))
        total = len(self.lines)
        if self.following:
            self.scroll_top = max(0, total - rows)
            self.cursor = max(0, total - 1)
        else:
            if self.cursor < self.scroll_top:
                self.scroll_top = self.cursor
            elif self.cursor >= self.scroll_top + rows:
                self.scroll_top = self.cursor - rows + 1
            self.scroll_top = max(0, min(self.scroll_top, max(0, total - rows)))
        window = self.lines[self.scroll_top:self.scroll_top + rows]
        result: list[FragmentLine] = []
        for offset, line in enumerate(window):
            if self.zoom_copy_safe:
                result.append(list(line))
            else:
                abs_line = self.scroll_top + offset
                prefix = ('class:cursor', '❯ ') if abs_line == self.cursor else ('', '  ')
                result.append([prefix, *line])
        while len(result) < rows:
            result.append([])
        return result

    def move(self, delta: int) -> None:
        self.following = False
        self.cursor = max(0, min(max(0, len(self.lines) - 1), self.cursor + delta))

    def scroll(self, delta: int, viewport_rows: int) -> None:
        self.following = False
        max_top = max(0, len(self.lines) - max(1, viewport_rows))
        self.scroll_top = max(0, min(max_top, self.scroll_top + delta))
        self.cursor = max(self.scroll_top, min(self.scroll_top + max(1, viewport_rows) - 1, self.cursor))

    def latest(self) -> None:
        self.following = True
        self.cursor = max(0, len(self.lines) - 1)

    @property
    def current_block(self) -> dict | None:
        for key, start, end in self.block_spans:
            if start <= self.cursor < end:
                return self.blocks_by_key.get(key)
        return None

    def find(self, query: str, *, backward: bool = False) -> bool:
        """Line-level forward/backward search across rendered lines + collapsed block search_text."""
        needle = (query or '').strip().casefold()
        if not needle:
            return False
        matched_lines: set[int] = {
            line_idx
            for line_idx, plain_lower in enumerate(self._line_search_index)
            if needle in plain_lower
        }
        # Include start line of any collapsed timeline block whose hidden search_text matches
        for key, start, end in self.block_spans:
            if any(start <= idx < end for idx in matched_lines):
                continue
            extra = (self.blocks_by_key.get(key) or {}).get('search_text') or ''
            if extra and needle in extra.casefold():
                matched_lines.add(start)
        if not matched_lines:
            return False
        matches = sorted(matched_lines)
        if backward:
            candidates = [pos for pos in matches if pos < self.cursor]
            target = candidates[-1] if candidates else matches[-1]
        else:
            candidates = [pos for pos in matches if pos > self.cursor]
            target = candidates[0] if candidates else matches[0]
        self.following = False
        self.cursor = target
        return True


def _member_line(row, selected, width):
    marker = '❯ ' if selected else '  '
    status = row.get('status')
    icons = {
        'running': '⚡', 'review_running': '⚡', 'external_input': '✋',
        'blocked': '✕', 'failed': '✕', 'completed': '▪', 'accepted': '▪',
    }
    text = clip_cells(f'{marker}{icons.get(status, "⏸")} {row["name"]}', width)
    style = 'class:work.done' if status in ('completed', 'accepted') else 'class:text.primary'
    return [('class:surface.selected' if selected else style, pad_cells(text, width))]


def navigation_lines(sections, section, focus, members, index, *, width, rows):
    """Keep section headers visible while scrolling the selected member into view."""
    width = max(18, int(width))
    rows = max(len(sections), int(rows))
    available = rows - len(sections)
    start = max(0, min(index - available // 2, len(members) - available))
    lines: list[FragmentLine] = []
    targets: list[tuple[str, object]] = []
    for key, title in sections:
        active = section == key
        arrow = '▾ ' if active else '▸ '
        suffix = f' ({len(members)})' if key == 'experts' else ''
        label = clip_cells(arrow + title + suffix, width)
        style = 'class:frame.title' if focus == 'nav' else 'class:work.active'
        lines.append([(style if active else 'class:text.muted', pad_cells(label, width))])
        targets.append(('section', key))
        if key == 'experts' and active:
            for pos in range(start, min(len(members), start + available)):
                lines.append(_member_line(members[pos], pos == index, width))
                targets.append(('expert', pos))
    while len(lines) < rows:
        lines.append([('', ' ' * width)])
    return lines, targets
