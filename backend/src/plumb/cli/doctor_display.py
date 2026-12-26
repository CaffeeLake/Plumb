"""Bilingual zero-CJK-leak formatter for interactive ``/doctor`` diagnostics."""

from __future__ import annotations

from plumb.cli.i18n import tr


def _format_sqlite_line(sqlite_info: dict) -> str:
    ver = sqlite_info.get('version') or '?'
    rec = sqlite_info.get('recommended') or '3.51.3'
    if sqlite_info.get('advisory_code') == 'sqlite_below_recommended' or sqlite_info.get('wal_reset_advisory'):
        return tr(
            f'SQLite：`{ver}` < `{rec}`（含 WAL-reset 风险；多专家并发建议升级 3.55+）',
            f'SQLite: `{ver}` < `{rec}` (WAL-reset risk; 3.55+ advised for multi-agent)',
        )
    return tr(f'SQLite：`{ver}`（满足推荐版本 >= `{rec}`）', f'SQLite: `{ver}` (meets recommended >= `{rec}`)')


def _format_write_gate_lines(gate: dict) -> list[str]:
    total = int(gate.get('total_acquisitions', 0) or 0)
    queue_d = int(gate.get('queue_depth', 0) or 0)
    timeouts = int(gate.get('busy_timeouts', 0) or 0)
    stage = gate.get('last_timeout_stage') or '-'
    max_wait = gate.get('max_wait_ms', 0.0)
    max_gate_hold = gate.get('max_gate_hold_ms', 0.0)
    max_begin = gate.get('max_begin_immediate_ms', 0.0)
    max_hold = gate.get('max_hold_ms', 0.0)
    max_body = gate.get('max_tx_body_ms', 0.0)
    max_commit = gate.get('max_commit_ms', 0.0)
    max_lbl = gate.get('max_hold_label') or '-'
    lines = [
        tr(
            f'写锁门控：排队 {queue_d} · 累计获取 {total} · 超时 {timeouts}（最近超时阶段：`{stage}`）',
            f'Write gate: queue {queue_d} · acquisitions {total} · timeouts {timeouts} (last stage: `{stage}`)',
        ),
        tr(
            f'等待与门控峰值：进程门排队 {max_wait}ms · 进程门占用 {max_gate_hold}ms · BEGIN IMMEDIATE 等待 {max_begin}ms',
            f'Wait & gate peaks: inproc_wait {max_wait}ms · gate_occupancy {max_gate_hold}ms · begin_immediate {max_begin}ms',
        ),
        tr(
            f'数据库事务持锁峰值：{max_hold}ms（`{max_lbl}` · 事务体 {max_body}ms · COMMIT {max_commit}ms）',
            f'DB tx lock peaks: db_hold {max_hold}ms (`{max_lbl}` · body {max_body}ms · commit {max_commit}ms)',
        ),
    ]
    holder = gate.get('active_holder')
    if isinstance(holder, dict) and holder.get('label'):
        h_lbl = holder['label']
        h_stage = holder.get('stage') or '-'
        gate_ms = holder.get('gate_held_ms', holder.get('held_ms', 0.0))
        db_ms = holder.get('db_held_ms', 0.0)
        if h_stage in ('inproc_gate', 'begin_immediate'):
            lines.append(tr(
                f'当前门控等待者：`{h_lbl}` · 阶段 `{h_stage}` · 等待数据库写锁 {gate_ms}ms（事务未开始）',
                f'Active gate waiter: `{h_lbl}` · stage `{h_stage}` · awaiting DB lock {gate_ms}ms (tx not started)',
            ))
        else:
            lines.append(tr(
                f'当前数据库持锁者：`{h_lbl}` · 阶段 `{h_stage}` · 数据库持锁 {db_ms}ms（门控占用 {gate_ms}ms）',
                f'Active DB lock holder: `{h_lbl}` · stage `{h_stage}` · DB held {db_ms}ms (gate {gate_ms}ms)',
            ))
    slow = gate.get('recent_slow_txs') or ()
    if slow and isinstance(slow[-1], dict):
        top = slow[-1]
        db_h = top.get('db_hold_ms', top.get('hold_ms', 0))
        beg_h = top.get('begin_immediate_ms', 0)
        lines.append(tr(
            f'最近慢事务：`{top.get("label", "-")}`（数据库持锁 {db_h}ms · '
            f'BEGIN 等待 {beg_h}ms · 事务体 {top.get("tx_body_ms", 0)}ms · 提交 {top.get("commit_wait_ms", 0)}ms）',
            f'Latest slow tx: `{top.get("label", "-")}` (db_hold {db_h}ms · '
            f'begin_wait {beg_h}ms · body {top.get("tx_body_ms", 0)}ms · commit {top.get("commit_wait_ms", 0)}ms)',
        ))
    return lines


def format_doctor_notice(payload: dict) -> str:
    """Render ``PlumbService.doctor()`` output into a compact, localized operator summary."""
    db_path = payload.get('database') or '-'
    integrity = payload.get('integrity') or 'unknown'
    schema = payload.get('schema_version', '?')
    cap = payload.get('capacity') or {}
    used, limit = cap.get('used', 0), cap.get('limit', 0)
    unconfirmed_res = len(payload.get('resources') or ())
    circuits = payload.get('provider_quota_circuits') or ()
    lines = [
        tr(
            f'工作区健康诊断：完整性=`{integrity}` · schema=v{schema} · 会话槽位={used}/{limit} · 数据库=`{db_path}`',
            f'Workspace health: integrity=`{integrity}` · schema=v{schema} · slots={used}/{limit} · db=`{db_path}`',
        ),
        _format_sqlite_line(payload.get('sqlite') or {}),
        *_format_write_gate_lines(payload.get('write_gate') or {}),
    ]
    if unconfirmed_res:
        lines.append(tr(
            f'未确认远端应用资源：{unconfirmed_res} 项（如实保留，未伪造清理确认）',
            f'Unconfirmed application resources: {unconfirmed_res} (preserved honestly)',
        ))
    if circuits:
        providers = ', '.join(str(c.get('provider_id') or 'default') for c in circuits if isinstance(c, dict))
        lines.append(tr(
            f'服务商配额熔断生效中：{providers}',
            f'Active provider quota circuit(s): {providers}',
        ))
    return '\n'.join(lines)
