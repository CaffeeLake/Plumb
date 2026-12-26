"""Kernel Blackboard publication, positive-claim detection, and VulnLedger synchronization."""

from __future__ import annotations

from contextlib import contextmanager
import csv
import hashlib
import io
import json
from pathlib import PurePosixPath
from threading import local
from typing import Sequence

from plumb.contracts.io_registry import EXPERT_IO_REGISTRY, PortType
from plumb.kernel.port_bus import (
    PACKET_ACCEPTED,
    PACKET_PROVISIONAL,
    PORT_PACKETS,
    list_packets,
    publish_packet,
)
from plumb.kernel.port_gate import extract_packet_capabilities_and_meta
from plumb.kernel.vuln_ledger import VulnLedgerReducer
from plumb.persistence.write_gate import RepositoryBusy, run_settlement_write

_REGISTRY_PRODUCER_EXPERTS = frozenset({
    'dynamic_prober',
    'bypass_tester',
    'review_attack_validator',
    'review_falsifier',
})
_ZERO_DAY_CLOSURE_EXPERTS = frozenset({
    'report_writer',
    'review_attack_validator',
    'report_compliance',
    'poc_author',
})
_DEFERRED_EXPORTS = local()
_SOURCES_CHANGED = 'Publication sources changed during export; a fresh publication result is required.'


def _active_deferred_queue() -> list | None:
    stack = getattr(_DEFERRED_EXPORTS, 'stack', None)
    return stack[-1] if stack else None


def clear_active_deferred_exports() -> None:
    queue = _active_deferred_queue()
    if queue is not None:
        queue.clear()


from plumb.kernel.store import active_tx_repo as _active_tx_repo


def _root_store_for_post_commit(store):
    repo = getattr(store, '_repo', None) if store is not None else None
    if repo is None:
        return store
    parent = getattr(repo, '_parent_repo', None)
    if parent is not None:
        from plumb.kernel.store import KernelStore

        return KernelStore(parent)
    return store


def _register_tx_deferred_exports(tx_repo, store, evidence, ids, items: Sequence[tuple]) -> None:
    tx_queue = getattr(tx_repo, '_deferred_port_exports', None)
    if tx_queue is None:
        tx_queue = []
        tx_repo._deferred_port_exports = tx_queue
    tx_queue.extend(items)
    root_store = _root_store_for_post_commit(store)
    tx_repo.register_post_commit(
        'port_disk_exports',
        lambda q=tx_queue, rs=root_store, ev=evidence, id_seq=ids: _flush_deferred_exports(rs, ev, id_seq, q),
    )


@contextmanager
def defer_port_disk_exports(store, evidence, ids):
    """Defer fsync-heavy registry/0day disk exports until after the outermost DB transaction commits."""
    stack = getattr(_DEFERRED_EXPORTS, 'stack', None)
    if stack is None:
        stack = []
        _DEFERRED_EXPORTS.stack = stack
    is_outermost = not stack
    queue = [] if is_outermost else stack[-1]
    stack.append(queue)
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        stack.pop()
    if is_outermost and succeeded and queue:
        tx_repo = _active_tx_repo(store)
        if tx_repo is not None:
            _register_tx_deferred_exports(tx_repo, store, evidence, ids, queue)
        else:
            _flush_deferred_exports(_root_store_for_post_commit(store), evidence, ids, queue)


def _flush_deferred_exports(store, evidence, ids, queue: list) -> None:
    items = list(queue)
    queue.clear()
    ordered = [
        *[it for it in items if it[0] == 'vuln_registry'],
        *[it for it in items if it[0] != 'vuln_registry'],
    ]
    seen: set[tuple] = set()
    for kind, work, extra in ordered:
        key = (
            kind,
            extra.get('task_id') or getattr(work, 'task_id', ''),
            getattr(work, 'work_order_id', ''),
            extra.get('product_id', ''),
            extra.get('epoch', 0),
            bool(extra.get('record_empty', False)),
        )
        if key in seen:
            continue
        seen.add(key)
        try:
            if kind == 'vuln_registry':
                _materialize_and_publish_vuln_registry(
                    store, evidence, ids, work,
                    product_id=extra['product_id'], epoch=extra['epoch'],
                )
            elif kind == 'zero_day':
                _maybe_stream_export_zero_days(store, evidence, ids, work)
            elif kind == 'zero_day_explicit':
                export_and_record_zero_days(
                    store,
                    evidence,
                    ids,
                    extra['task_id'],
                    work=work,
                    record_empty=bool(extra.get('record_empty', False)),
                )
        except RepositoryBusy:
            # Primary delivery already committed; terminal goal publication re-verifies fail-closed.
            continue


def has_port_bus(store, task_id: str) -> bool:
    """Return True when the task uses the Typed Port Blackboard."""
    if store is None or not hasattr(store, '_repo'):
        return False
    if bool(list_packets(store, task_id, include_inactive=True)):
        return True
    try:
        events = store.list_events(
            task_id,
            kinds=('dag_task_registered', 'product_research_registered', 'dag_port_bus_initialized'),
        )
    except Exception:
        return False
    return any(
        ev.get('regime') == 'DAG'
        or ev.get('kind') in ('dag_task_registered', 'dag_port_bus_initialized')
        for ev in events
    )


def current_dag_epoch(store, task_id: str) -> int:
    """Return the current Epoch number recorded for ``task_id`` (defaults to 1)."""
    if store is None or not hasattr(store, '_repo'):
        return 1
    loaded = store._repo.load('dag_epochs', task_id)
    if loaded is not None and isinstance(loaded[0], dict):
        return max(1, int(loaded[0].get('epoch', 1)))
    return 1


def has_positive_findings(
    expert_id: str,
    delivery,
    artifacts: Sequence[dict],
    evidence,
    task_id: str,
) -> bool:
    """Inspect submitted artifacts (or inline findings) to determine whether positive claims exist."""
    contract = EXPERT_IO_REGISTRY.get(expert_id)
    if not artifacts:
        return bool(getattr(delivery, 'findings', ()))

    raw_by_path: dict[str, bytes] = {}
    for item in artifacts:
        if not isinstance(item, dict) or not item.get('relative_path'):
            continue
        rel = str(item['relative_path']).strip().lstrip('/')
        try:
            if 'bytes_data' in item and isinstance(item['bytes_data'], (bytes, bytearray)):
                raw_by_path[rel] = bytes(item['bytes_data'])
            elif 'content' in item and isinstance(item['content'], (bytes, str)):
                val = item['content']
                raw_by_path[rel] = val if isinstance(val, bytes) else val.encode('utf-8')
            elif item.get('artifact_ref') and evidence is not None:
                raw_by_path[rel] = evidence.read_bytes(task_id, str(item['artifact_ref']))
        except Exception:
            continue

    # Check static candidate point bundles (excluding refuted / not_applicable point.json records)
    point_json_paths = [
        p for p in raw_by_path
        if len(PurePosixPath(p).parts) == 3
        and PurePosixPath(p).parts[0] == 'points'
        and PurePosixPath(p).parts[2] == 'point.json'
    ]
    if point_json_paths:
        for p in point_json_paths:
            try:
                pdoc = json.loads(raw_by_path[p].decode('utf-8'))
            except Exception:
                pdoc = {}
            if not isinstance(pdoc, dict) or str(pdoc.get('coverage_status') or '').strip().lower() not in (
                'refuted', 'not_applicable',
            ):
                return True

    if 'coverage_matrix.csv' in raw_by_path:
        for row in _csv_rows(raw_by_path['coverage_matrix.csv']):
            if row.get('result') == 'candidate':
                return True
        if contract is not None and any(
            s.port_type == PortType.STATIC_CANDIDATE_BUNDLE for s in contract.outputs
        ):
            return False

    if 'dynamic_verification_result.json' in raw_by_path:
        try:
            doc = json.loads(raw_by_path['dynamic_verification_result.json'].decode('utf-8'))
            items = doc.get('verified_vulnerabilities') or []
            return any(
                isinstance(it, dict) and it.get('verdict', 'exists') == 'exists'
                for it in items
            )
        except Exception:
            return False

    if 'verdict_index.csv' in raw_by_path:
        return any(r.get('verdict') == 'exists' for r in _csv_rows(raw_by_path['verdict_index.csv']))

    for csv_name in (
        'chain_index.csv',
        'aggregated_chain_index.csv',
        'poc_index.csv',
        'hardening_bypasses.csv',
        'verified_bypasses.csv',
        'bypass_plan_index.csv',
        'bypass_plans.csv',
        'hardcoded_credentials.csv',
        'credentials_secrets.csv',
        'harvested_materials.csv',
        'module_resolution_index.csv',
        'reclaim_index.csv',
        'fake_object_index.csv',
        'oracle_index.csv',
        'binary_exploit_index.csv',
    ):
        if csv_name in raw_by_path:
            rows = _csv_rows(raw_by_path[csv_name])
            if not rows:
                return False
            if csv_name in ('hardening_bypasses.csv', 'verified_bypasses.csv'):
                verdict_vals = [
                    str(r.get('verdict') or r.get('bypass_status') or r.get('status') or '').strip().lower()
                    for r in rows
                ]
                if any(verdict_vals) and all(
                    v in ('not_bypassed', 'refuted', 'no', 'failed') for v in verdict_vals if v
                ):
                    return False
            return True

    if 'evidence.json' in raw_by_path and 'poc.py' in raw_by_path:
        if not raw_by_path['poc.py'].strip() or not raw_by_path['evidence.json'].strip():
            return False
        try:
            ev_doc = json.loads(raw_by_path['evidence.json'].decode('utf-8'))
        except Exception:
            return False
        if isinstance(ev_doc, dict):
            if ev_doc.get('success') is False or ev_doc.get('auth_ready') is False:
                return False
            if str(ev_doc.get('status', '')).strip().lower() in ('failed', 'blocked', 'none', 'not_found'):
                return False
            return bool(ev_doc)
        if isinstance(ev_doc, list):
            return len(ev_doc) > 0

    for py_or_json in ('poc.py',):
        if py_or_json in raw_by_path and raw_by_path[py_or_json].strip():
            return True

    if contract is not None:
        for slot in contract.outputs:
            _caps, meta = extract_packet_capabilities_and_meta(
                expert_id, slot.name, artifacts, evidence, task_id,
            )
            for count_key in ('candidate_count', 'exists_count', 'chain_count', 'poc_count'):
                if count_key in meta:
                    return int(meta[count_key]) > 0

    return bool(getattr(delivery, 'findings', ()))


def publish_delivery_ports_and_ledger(
    store,
    evidence,
    ids,
    work,
    session_id: str,
    delivery_id: str,
    artifacts: Sequence[dict],
    *,
    provisional: bool = False,
) -> list[dict]:
    """Publish OutputSlot packets onto PortBus and reduce accepted verdicts into VulnLedger."""
    if (
        store is None
        or evidence is None
        or work is None
        or getattr(work, 'acceptance_scope', 'research') == 'delivery_repair'
    ):
        return []
    if getattr(work, 'exit_review_for', ''):
        return []
    contract = EXPERT_IO_REGISTRY.get(work.expert_id)
    if contract is None:
        return []

    task_stored = store.load_task(work.task_id)
    product_id = task_stored.record.product_id if task_stored is not None else ''
    epoch = current_dag_epoch(store, work.task_id)
    pkt_status = PACKET_PROVISIONAL if provisional else PACKET_ACCEPTED

    published_packets: list[dict] = []
    # Blocked-state host:limited_report snapshots (acceptance_effect=none) must never write or
    # supersede the formal singleton PortType.PRODUCT_REPORT_BUNDLE slot; they are tracked solely
    # via limited_report_settled and stage_deliveries limited permissions.
    skip_report_bundle = getattr(work, 'research_stage', '') == 'host:limited_report'
    if artifacts and contract.outputs:
        for slot in contract.outputs:
            if skip_report_bundle and slot.port_type == PortType.PRODUCT_REPORT_BUNDLE:
                continue
            caps, meta = extract_packet_capabilities_and_meta(
                work.expert_id, slot.name, artifacts, evidence, work.task_id,
            )
            if getattr(work, 'depends_on', ()):
                meta = {**meta, 'upstream_work_orders': list(work.depends_on)}
            pkt = publish_packet(
                store,
                task_id=work.task_id,
                port_type=slot.port_type,
                producer_expert_id=work.expert_id,
                work_order_id=work.work_order_id,
                artifacts=artifacts,
                capabilities=caps,
                summary_meta=meta,
                session_id=session_id,
                delivery_id=delivery_id,
                slot_name=slot.name,
                status=pkt_status,
                epoch=epoch,
            )
            published_packets.append(pkt)

    if not provisional and artifacts and not skip_report_bundle:
        VulnLedgerReducer.ingest_delivery(
            store,
            evidence,
            task_id=work.task_id,
            expert_id=work.expert_id,
            delivery_id=delivery_id,
            artifacts=artifacts,
            product_id=product_id,
        )
        from plumb.kernel.work_replacement import (
            reconcile_settled_env_work,
            reconcile_settled_prober_micro_batches,
        )

        reconcile_settled_prober_micro_batches(store, ids, work.task_id)
        if work.expert_id == 'deployment_engineer':
            reconcile_settled_env_work(store, ids, work.task_id)
        if work.expert_id in _REGISTRY_PRODUCER_EXPERTS and product_id:
            _schedule_vuln_registry(
                store, evidence, ids, work, product_id=product_id, epoch=epoch,
            )
    if not provisional:
        if not skip_report_bundle:
            _schedule_zero_day_export(store, evidence, ids, work)
        from plumb.kernel.material_input_state import reconcile_material_inputs

        reconcile_material_inputs(store, evidence, ids, work.task_id,
                                  reason='Accepted material publication changed the available inputs.')

    return published_packets


def _mark_vuln_registry_scheduled(tx_repo, work, *, product_id: str, epoch: int) -> None:
    """Record a zero-DDL scheduled marker inside ``REGISTRY_COLLECTION`` within the primary transaction."""
    if tx_repo is None or not product_id:
        return
    from plumb.kernel.validated_vulnerability_registry import REGISTRY_COLLECTION

    load_fn = getattr(tx_repo, 'load', None)
    save_fn = getattr(tx_repo, 'save', None)
    if not (callable(load_fn) and callable(save_fn)):
        return
    existing = load_fn(REGISTRY_COLLECTION, product_id)
    if isinstance(existing, tuple) and len(existing) == 2 and isinstance(existing[0], dict):
        prev_doc, prev_rev = existing[0], existing[1]
        updated = {
            **prev_doc,
            'product_id': product_id,
            'publication_scheduled': True,
            'last_scheduled_task_id': getattr(work, 'task_id', '') or prev_doc.get('last_scheduled_task_id', ''),
            'last_scheduled_work_order_id': getattr(work, 'work_order_id', '') or prev_doc.get('last_scheduled_work_order_id', ''),
            'last_scheduled_epoch': epoch,
        }
        save_fn(REGISTRY_COLLECTION, product_id, updated, prev_rev)
    else:
        save_fn(
            REGISTRY_COLLECTION,
            product_id,
            {
                'product_id': product_id,
                'publication_scheduled': True,
                'last_scheduled_task_id': getattr(work, 'task_id', ''),
                'last_scheduled_work_order_id': getattr(work, 'work_order_id', ''),
                'last_scheduled_epoch': epoch,
            },
            0,
        )


def _schedule_vuln_registry(store, evidence, ids, work, *, product_id: str, epoch: int) -> None:
    item = ('vuln_registry', work, {'product_id': product_id, 'epoch': epoch})
    tx_repo = _active_tx_repo(store)
    if tx_repo is not None:
        _mark_vuln_registry_scheduled(tx_repo, work, product_id=product_id, epoch=epoch)
    queue = _active_deferred_queue()
    if queue is not None:
        queue.append(item)
        return
    if tx_repo is not None:
        _register_tx_deferred_exports(tx_repo, store, evidence, ids, (item,))
        return
    _materialize_and_publish_vuln_registry(
        _root_store_for_post_commit(store), evidence, ids, work, product_id=product_id, epoch=epoch,
    )


def _schedule_zero_day_export(store, evidence, ids, work) -> None:
    item = ('zero_day', work, {})
    queue = _active_deferred_queue()
    if queue is not None:
        queue.append(item)
        return
    tx_repo = _active_tx_repo(store)
    if tx_repo is not None:
        _register_tx_deferred_exports(tx_repo, store, evidence, ids, (item,))
        return
    _maybe_stream_export_zero_days(_root_store_for_post_commit(store), evidence, ids, work)


def promote_provisional_packets(store, evidence, ids, source_work, delivery_id: str) -> None:
    """Upgrade any provisional PortPackets of ``source_work`` to accepted and sync VulnLedger."""
    if store is None or evidence is None or source_work is None:
        return
    accepted = next((row for row in reversed(store.list_deliveries_for_work_order(source_work.work_order_id))
        if row.get('disposition') == 'accepted'
        and delivery_id in (row['delivery_id'], row.get('source_delivery_id'))), None)
    if accepted is None:
        raise ValueError('Port promotion requires the exact accepted source Delivery.')
    delivery_id = accepted['delivery_id']
    with store.transaction() as tx:
        repo = tx._repo
        promoted_artifacts: list[dict] = []
        session_id = ''
        for rec_id, body, rev in repo.list_collection(PORT_PACKETS, task_id=source_work.task_id):
            if (
                body.get('work_order_id') == source_work.work_order_id
                and body.get('status') == PACKET_PROVISIONAL
                and body.get('delivery_id') in (accepted['delivery_id'], accepted.get('source_delivery_id'))
                and body.get('session_id') == accepted['session_id']
            ):
                updated = {**body, 'status': PACKET_ACCEPTED, 'delivery_id': delivery_id or body.get('delivery_id', '')}
                repo.save(PORT_PACKETS, rec_id, updated, rev)
                if not promoted_artifacts and body.get('artifacts'):
                    promoted_artifacts = list(body['artifacts'])
                session_id = session_id or str(body.get('session_id', ''))

    if not promoted_artifacts:
        promoted_artifacts = list(accepted.get('artifacts') or ())
        session_id = str(accepted['session_id'])

    if promoted_artifacts:
        publish_delivery_ports_and_ledger(
            store,
            evidence,
            ids,
            source_work,
            session_id,
            delivery_id,
            promoted_artifacts,
            provisional=False,
        )
    else:
        if getattr(source_work, 'research_stage', '') != 'host:limited_report':
            _schedule_zero_day_export(store, evidence, ids, source_work)


def _maybe_stream_export_zero_days(store, evidence, ids, work) -> None:
    """Publish after acceptance and retain a visible result for the evaluated sources."""
    if store is None or evidence is None or work is None:
        return
    expert_id = getattr(work, 'expert_id', '')
    task_id = getattr(work, 'task_id', '')
    if not task_id:
        return
    if expert_id not in _ZERO_DAY_CLOSURE_EXPERTS:
        if expert_id not in ('review_falsifier', 'dynamic_prober'):
            return
        from plumb.kernel.zero_day_exporter import read_zero_day_outputs

        has_prior_export = bool(store.list_events(task_id, kinds=('zero_day_exported',))) or (
            read_zero_day_outputs(store, task_id).get('finding_count', 0) > 0
        )
        if not has_prior_export:
            return
    export_and_record_zero_days(store, evidence, ids, task_id, work=work)


def export_and_record_zero_days(store, evidence, ids, task_id, *, work=None, record_empty=False):
    tx_repo = _active_tx_repo(store)
    if tx_repo is not None:
        _register_tx_deferred_exports(
            tx_repo,
            store,
            evidence,
            ids,
            (('zero_day_explicit', work, {'task_id': task_id, 'record_empty': bool(record_empty)}),),
        )
        return None
    from plumb.kernel.product_findings import ProductFindingsError
    from plumb.kernel.publication_status import publication_source_basis, record_publication_diagnostic
    from plumb.kernel.zero_day_exporter import ZeroDayExportError, export_zero_day_outputs

    basis = publication_source_basis(store, task_id)
    try:
        export_res = export_zero_day_outputs(store=store, evidence=evidence, task_id=task_id)
    except Exception as error:
        run_settlement_write(
            lambda: record_publication_diagnostic(
                store,
                ids,
                task_id,
                basis,
                status='failed',
                reason=str(error),
                diagnostics=[{'code': type(error).__name__, 'reason': str(error)}],
                work=work,
            )
        )
        expected = (OSError, UnicodeError, json.JSONDecodeError, csv.Error,
                    ProductFindingsError, ZeroDayExportError)
        if not isinstance(error, expected):
            raise
        return
    record_publication_result(store, ids, task_id, basis, export_res, work=work, record_empty=record_empty)
    return export_res


def _export_pairs(events):
    active, retracted = set(), set()
    for event in events:
        if event['kind'] not in ('zero_day_exported', 'zero_day_retracted'):
            continue
        for item in event.get('findings') or ([event] if event.get('directory_path') else ()):
            pair = (item['directory_path'], item.get('poc_sha256', ''))
            if event['kind'] == 'zero_day_exported':
                active.add(pair)
                retracted.discard(pair)
            else:
                active.discard(pair)
                retracted.add(pair)
    return active, retracted


def _published_event(task_id, work, basis, result, item, diagnostics, *, outdated=False):
    status = 'outdated' if outdated else 'partial' if diagnostics else 'published'
    reason = _SOURCES_CHANGED if outdated else (
        'Some findings did not meet publication requirements.' if diagnostics else '')
    return {'kind': 'zero_day_exported', 'task_id': task_id,
            'work_order_id': work.work_order_id if work else '', 'expert_id': work.expert_id if work else '',
            **{key: item.get(key, '') for key in ('product_name', 'product_version', 'vul_name',
                                                 'chain_id', 'poc_id', 'directory_path', 'poc_sha256')},
            'output_root': result.get('output_root', ''), 'exported_count': 1,
            'publication_exported_count': result['exported_count'],
            'finding_count': result['finding_count'], 'findings': [item],
            'source_basis': basis, 'publication_status': status, 'reason': reason,
            'diagnostics': diagnostics, 'simulation': True}


def _retracted_event(task_id, work, basis, item):
    return {'kind': 'zero_day_retracted', 'task_id': task_id,
            'work_order_id': work.work_order_id if work else '', 'expert_id': work.expert_id if work else '',
            **{key: item.get(key, '') for key in ('vul_name', 'directory_path', 'retracted_path',
                                                 'poc_sha256', 'reason')},
            'source_basis': basis, 'simulation': True}


def record_publication_result(store, ids, task_id, basis, result, *, work=None, record_empty=False):
    from plumb.kernel.publication_status import (
        PUBLICATION_EVENTS, append_publication_event, export_diagnostics,
        has_publication_sources, latest_publication_result, publication_source_basis,
        record_publication_diagnostic,
    )

    diagnostics = export_diagnostics(result)
    def _write_pub_once():
        with store.transaction(label='port_publication.record_result') as transaction:
            # Disk export runs outside the acceptance transaction; late sources cannot inherit its success.
            current_basis = publication_source_basis(transaction, task_id)
            outdated = basis != current_basis
            local_diag = list(diagnostics)
            if outdated:
                local_diag.append({'code': 'publication_sources_changed', 'reason': _SOURCES_CHANGED,
                                   'current_source_basis': current_basis})
            events = transaction.list_events(task_id, kinds=PUBLICATION_EVENTS)
            active, retracted = _export_pairs(events)
            for item in result.get('retracted_findings', ()):
                if (item['directory_path'], item.get('poc_sha256', '')) not in retracted:
                    append_publication_event(transaction, ids, _retracted_event(task_id, work, basis, item))
            latest = latest_publication_result(events, basis)
            needs_result = (latest is None or latest['kind'] != 'zero_day_exported'
                            or latest.get('diagnostics', []) != local_diag
                            or latest.get('publication_exported_count') != result['exported_count'])
            for item in result.get('findings', ()):
                pair = (item['directory_path'], item.get('poc_sha256', ''))
                if pair not in active or needs_result:
                    append_publication_event(transaction, ids,
                        _published_event(task_id, work, basis, result, item, local_diag, outdated=outdated))
                    needs_result = False
            if not result['exported_count'] and (outdated or record_empty or has_publication_sources(basis)):
                reason = '; '.join(dict.fromkeys(row['reason'] for row in local_diag))
                if not reason and not has_publication_sources(basis):
                    reason = '本次检查没有可发布候选：已接纳的 chain/poc/report 作者来源尚未齐备。'
                record_publication_diagnostic(
                    transaction, ids, task_id, basis,
                    status='outdated' if outdated else 'blocked' if local_diag else 'empty',
                    reason=reason or 'No findings meet strict publication requirements.',
                    diagnostics=local_diag, work=work)

    run_settlement_write(_write_pub_once)


def _active_registry_packet_matches_basis(store, task_id: str, expected_basis: list) -> bool:
    if not task_id:
        return True
    active_pkts = [
        p for p in list_packets(store, task_id, port_type=PortType.VALIDATED_VULN_REGISTRY)
        if p.status == PACKET_ACCEPTED
    ]
    if not active_pkts:
        return False
    meta = active_pkts[-1].summary_meta or {}
    return meta.get('source_basis') == expected_basis


def _materialize_and_publish_vuln_registry(
    store,
    evidence,
    ids,
    work,
    *,
    product_id: str,
    epoch: int,
) -> None:
    from plumb.kernel.material_input_state import reconcile_material_inputs
    from plumb.kernel.validated_vulnerability_registry import (
        REGISTRY_COLLECTION,
        REGISTRY_NAME,
        accepted_registry_delivery_basis,
        build_validated_vulnerability_registry,
        is_registry_snapshot_stale,
        render_validated_vulnerability_registry_bytes,
        write_validated_vulnerability_registry,
    )

    root_store = _root_store_for_post_commit(store)
    task_id = getattr(work, 'task_id', '') if work is not None else ''
    wo_id = getattr(work, 'work_order_id', '') if work is not None else ''
    expert_id = getattr(work, 'expert_id', '') if work is not None else 'dynamic_prober'

    for _attempt in range(3):
        pre_basis = accepted_registry_delivery_basis(root_store, product_id)
        try:
            rows = build_validated_vulnerability_registry(root_store, evidence, product_id=product_id)
        except Exception:
            return
        post_basis = accepted_registry_delivery_basis(root_store, product_id)
        if post_basis != pre_basis:
            continue

        raw_bytes = render_validated_vulnerability_registry_bytes(rows)
        ref_id = None
        if task_id:
            suffix = (
                ids.mint('ev')
                if ids is not None
                else f'sha-{hashlib.sha256(raw_bytes).hexdigest()[:16]}'
            )
            ref_id = f'vuln-registry-{task_id}-{suffix}'
            evidence.put(task_id, ref_id, raw_bytes, kind='validated_vulnerability_registry')
        active_count = sum(1 for r in rows if r.get('row_state') == 'active')

        def _write_reg_once() -> str:
            event_id = ids.mint('evt') if ids is not None else None
            with root_store.transaction(label='port_publication.vuln_registry') as tx:
                tx_basis = accepted_registry_delivery_basis(tx, product_id)
                cur_loaded = tx._repo.load(REGISTRY_COLLECTION, product_id)
                cur_doc = (
                    cur_loaded[0]
                    if (isinstance(cur_loaded, tuple) and len(cur_loaded) == 2 and isinstance(cur_loaded[0], dict))
                    else None
                )
                want_port_pkt = bool(task_id and ref_id and (work is not None or has_port_bus(tx, task_id)))
                pkt_current = (not want_port_pkt) or _active_registry_packet_matches_basis(tx, task_id, tx_basis)
                if tx_basis != pre_basis or is_registry_snapshot_stale(rows, pre_basis, cur_doc):
                    if (
                        cur_doc is not None
                        and isinstance(cur_doc.get('rows'), list)
                        and cur_doc.get('source_basis') == tx_basis
                        and not cur_doc.get('publication_scheduled')
                        and pkt_current
                    ):
                        return 'already_current'
                    return 'retry_stale'

                reg_current = (
                    cur_doc is not None
                    and isinstance(cur_doc.get('rows'), list)
                    and cur_doc.get('source_basis') == tx_basis
                    and cur_doc.get('rows') == rows
                    and not cur_doc.get('publication_scheduled')
                )
                if not reg_current:
                    receipt = write_validated_vulnerability_registry(
                        rows,
                        sessions_root=tx.sessions_root,
                        product_id=product_id,
                        store=tx,
                        source_basis=tx_basis,
                    )
                    if event_id is not None and task_id:
                        tx.append_event(event_id, {
                            **receipt,
                            'task_id': task_id,
                            'work_order_id': wo_id,
                            'simulation': True,
                        })
                else:
                    # Still guarantee post-commit disk self-heal if the CSV file was missing.
                    write_validated_vulnerability_registry(
                        rows,
                        sessions_root=tx.sessions_root,
                        product_id=product_id,
                        store=None,
                        source_basis=tx_basis,
                    )

                if want_port_pkt and not pkt_current:
                    publish_packet(
                        tx,
                        task_id=task_id,
                        port_type=PortType.VALIDATED_VULN_REGISTRY,
                        producer_expert_id=expert_id or 'dynamic_prober',
                        work_order_id=wo_id,
                        artifacts=[{
                            'relative_path': REGISTRY_NAME,
                            'artifact_ref': ref_id,
                            'bytes': len(raw_bytes),
                            'media_type': 'text/csv',
                        }],
                        summary_meta={
                            'row_count': len(rows),
                            'exists_count': active_count,
                            'active_row_count': active_count,
                            'source_basis': tx_basis,
                        },
                        status=PACKET_ACCEPTED,
                        epoch=epoch,
                    )
                    if ids is not None:
                        reconcile_material_inputs(
                            tx,
                            evidence,
                            ids,
                            task_id,
                            reason='Validated vulnerability registry materialized.',
                        )
                return 'committed'

        outcome = run_settlement_write(_write_reg_once)
        if outcome != 'retry_stale':
            return


def reconcile_deferred_port_publications(
    store,
    evidence,
    ids=None,
    *,
    task_id: str = '',
    product_id: str = '',
) -> None:
    """Out-of-transaction $O(1)$-fast-path self-heal for deferred registry and 0-day exports."""
    from pathlib import Path
    from plumb.persistence.write_gate import is_transient_storage_busy

    if store is None or evidence is None or _active_tx_repo(store) is not None:
        return
    repo = getattr(store, '_repo', None)
    if repo is None or not callable(getattr(repo, 'load', None)):
        return

    from plumb.kernel.ids import IdSequencer
    from plumb.kernel.material_input_state import MATERIAL_WAITS, reconcile_material_inputs
    from plumb.kernel.records import WorkOrder
    from plumb.kernel.validated_vulnerability_registry import (
        REGISTRY_COLLECTION,
        accepted_registry_delivery_basis,
        registry_path,
    )

    owned_ids = None
    eff_ids = ids
    if eff_ids is None:
        repo_path = getattr(repo, 'path', None)
        if repo_path is not None:
            ids_path = Path(repo_path).with_suffix('.ids.sqlite')
            if ids_path.is_file():
                try:
                    owned_ids = IdSequencer(path=ids_path)
                    eff_ids = owned_ids
                except Exception:
                    owned_ids = None

    try:
        resolved_pid = product_id
        if not resolved_pid and task_id:
            loaded_task = store.load_task(task_id)
            if loaded_task is not None:
                resolved_pid = loaded_task.record.product_id

        if resolved_pid:
            reg_loaded = repo.load(REGISTRY_COLLECTION, resolved_pid)
            reg_doc = (
                reg_loaded[0]
                if (isinstance(reg_loaded, tuple) and len(reg_loaded) == 2 and isinstance(reg_loaded[0], dict))
                else None
            )
            expected_basis = accepted_registry_delivery_basis(store, resolved_pid)
            scheduled = bool(reg_doc and reg_doc.get('publication_scheduled'))
            has_source = scheduled or bool(expected_basis) or (reg_doc is not None and isinstance(reg_doc.get('rows'), list))
            if has_source:
                eff_tid = task_id or str((reg_doc or {}).get('last_scheduled_task_id') or '')
                eff_wo_id = str((reg_doc or {}).get('last_scheduled_work_order_id') or '')
                eff_epoch = int((reg_doc or {}).get('last_scheduled_epoch') or (current_dag_epoch(store, eff_tid) if eff_tid else 1))
                reg_ok = (
                    reg_doc is not None
                    and isinstance(reg_doc.get('rows'), list)
                    and not scheduled
                    and reg_doc.get('source_basis') == expected_basis
                )
                sessions_root = getattr(store, 'sessions_root', None)
                disk_ok = bool(sessions_root and registry_path(sessions_root, resolved_pid).is_file())
                pkt_ok = (not eff_tid) or (not has_port_bus(store, eff_tid)) or _active_registry_packet_matches_basis(store, eff_tid, expected_basis)
                if not (reg_ok and disk_ok and pkt_ok):
                    work_obj = None
                    if eff_wo_id:
                        stored_wo = store.load_work_order(eff_wo_id)
                        if stored_wo is not None:
                            work_obj = stored_wo.record
                    if work_obj is None and eff_tid and (scheduled or has_port_bus(store, eff_tid)):
                        work_obj = WorkOrder(eff_wo_id or 'wo-registry-heal', eff_tid, 'registry self-heal', (), 'dynamic_prober')
                    try:
                        _materialize_and_publish_vuln_registry(
                            store, evidence, eff_ids, work_obj, product_id=resolved_pid, epoch=eff_epoch,
                        )
                    except Exception as err:
                        if not is_transient_storage_busy(err):
                            raise
                elif eff_tid and eff_ids is not None and any(
                    w.record.status in ('blocked', 'waiting')
                    and w.record.waiting_for in MATERIAL_WAITS
                    and not w.record.attempts
                    for w in store.list_work_orders(eff_tid)
                ):
                    try:
                        def _wake_materials():
                            with store.transaction(label='port_publication.wake_materials') as tx:
                                reconcile_material_inputs(
                                    tx, evidence, eff_ids, eff_tid,
                                    reason='Validated vulnerability registry reconciled.',
                                )
                        run_settlement_write(_wake_materials)
                    except Exception as err:
                        if not is_transient_storage_busy(err):
                            raise

        if task_id and eff_ids is not None:
            from plumb.kernel.publication_status import (
                PUBLICATION_EVENTS,
                has_publication_sources,
                latest_publication_result,
                publication_source_basis,
            )
            from plumb.kernel.zero_day_exporter import read_zero_day_outputs

            basis = publication_source_basis(store, task_id)
            has_disk_0day = read_zero_day_outputs(store, task_id).get('finding_count', 0) > 0
            if has_publication_sources(basis) or has_disk_0day:
                pub_events = store.list_events(task_id, kinds=PUBLICATION_EVENTS)
                latest = latest_publication_result(pub_events, basis)
                if latest is None or latest.get('publication_status') == 'outdated':
                    try:
                        export_and_record_zero_days(store, evidence, eff_ids, task_id)
                    except Exception as err:
                        if not is_transient_storage_busy(err):
                            raise
    finally:
        if owned_ids is not None:
            owned_ids.close()


def _csv_rows(raw: bytes) -> list[dict[str, str]]:
    try:
        return list(csv.DictReader(io.StringIO(raw.decode('utf-8'), newline='')))
    except Exception:
        return []
