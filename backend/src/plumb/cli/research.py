"""CLI contracts for complete product research, scheduling and knowledge lifecycle."""

import argparse
import json
import os
from math import isfinite
from pathlib import Path

from plumb.contracts.workflow_profiles import WORKFLOW_PROFILE_CHOICES, normalize_workflow_profile


COMMANDS = frozenset({
    'start-research', 'research-state', 'run-research', 'enqueue', 'takeover',
    'scheduler-tick', 'work', 'knowledge', 'knowledge-action', 'learning-action', 're-review',
    'retry-publication',
})


def _add_trailing_transport(parser):
    parser.add_argument('--transport', dest='executor_transport', choices=('exec', 'app-server'),
                        default=argparse.SUPPRESS, help=argparse.SUPPRESS)


def add_research_parsers(sub, *, common=None):
    parent_list = [common] if common is not None else []
    start = sub.add_parser('start-research', parents=parent_list,
                           help='Import versioned artifacts under a new contract.')
    _add_trailing_transport(start)
    for name in ('scope', 'goal'):
        start.add_argument(f'--{name}', required=True)
    for name, kind in (('rounds', int), ('tokens', int), ('wall', float), ('cost', float)):
        start.add_argument(f'--{name}', type=kind, help=argparse.SUPPRESS)
    start.add_argument('--read-root', action='append', default=[])
    start.add_argument('--artifact', nargs=3, action='append', default=[],
                       metavar=('PATH', 'TYPE', 'VERSION'), help='Repeat; TYPE is source, jar or elf.')
    start.add_argument('--source-receipt', action='append', default=[],
                       help='Import an explicitly acquired source receipt; repeat for multiple receipts.')
    start.add_argument('--regime', choices=('A', 'B', 'C', 'DAG'), default='DAG')
    start.add_argument('--max-cycles', type=int, default=1)
    if common is None:
        start.add_argument('--profile', '--workflow-profile', dest='workflow_profile',
                           choices=WORKFLOW_PROFILE_CHOICES, default=argparse.SUPPRESS,
                           help='Workflow profile for research task execution.')
    start.add_argument('--deployment', help='JSON file containing the exact deployment contract.')
    start.add_argument('--authorize-execution', action='store_true',
                       help='Authorize only the supplied deployment and probe contract.')
    for name in ('research-state', 'run-research', 'enqueue'):
        p = sub.add_parser(name, parents=parent_list)
        _add_trailing_transport(p)
        p.add_argument('task_id')
    publication = sub.add_parser('retry-publication', parents=parent_list,
                                 help='Retry strict publication without resuming research.')
    _add_trailing_transport(publication)
    publication.add_argument('task_id')
    takeover = sub.add_parser('takeover', parents=parent_list,
                              help='Reconcile owned resources before optional resumption.')
    _add_trailing_transport(takeover)
    takeover.add_argument('task_id')
    takeover.add_argument('--resume', action='store_true')
    review = sub.add_parser('re-review', parents=parent_list,
                            help='Queue a correction of a failed independent review.')
    _add_trailing_transport(review)
    review.add_argument('task_id')
    review.add_argument('review_work_order_id', help='The settled unsuccessful review work order.')
    review.add_argument('--reason', required=True, help='The concrete reason for reassessment.')
    tick = sub.add_parser('scheduler-tick', parents=parent_list,
                          help='Drive one pass over the persistent queue.')
    _add_trailing_transport(tick)
    work = sub.add_parser('work', parents=parent_list,
                          help='Continuously drive the persistent queue until interrupted.')
    _add_trailing_transport(work)
    work.add_argument('--interval', type=float, default=1.0)
    _add_knowledge_parsers(sub, parents=parent_list)


def _add_knowledge_parsers(sub, *, parents=()):
    search = sub.add_parser('knowledge', parents=list(parents), help='Search this task\'s applicable facts.')
    search.add_argument('task_id')
    search.add_argument('--query', default='')
    for name in ('knowledge-action', 'learning-action'):
        command = sub.add_parser(name, parents=list(parents),
                                 help='Apply a lifecycle action with an explicit JSON payload.')
        command.add_argument('task_id')
        command.add_argument('action')
        command.add_argument('--payload', help='JSON object file; omitted means an empty object.')


def dispatch_research(service, args):
    if args.command == 'start-research':
        raw_wp = getattr(args, 'workflow_profile', None)
        if not raw_wp and (getattr(args, 'workspace', None) or os.environ.get('PLUMB_WORKSPACE')):
            from plumb.config import resolve_workspace
            from plumb.runtime_config import load_runtime_config

            try:
                cfg = load_runtime_config(resolve_workspace(getattr(args, 'workspace', None)))
                raw_wp = cfg.research.get('workflow_profile') or None
            except Exception:
                raw_wp = None
        if not raw_wp:
            raw_wp = (os.environ.get('PLUMB_WORKFLOW_PROFILE') or '').strip() or None
        workflow_profile = normalize_workflow_profile(raw_wp) if raw_wp else None
        return service.start_research(
            scope=args.scope, goal=args.goal, rounds=args.rounds, tokens=args.tokens,
            wall_clock_s=args.wall, cost_usd=args.cost, read_roots=tuple(args.read_root),
            artifacts=[{'path': path, 'artifact_type': kind, 'version': version}
                       for path, kind, version in args.artifact],
            source_receipts=args.source_receipt,
            regime=args.regime, max_cycles=args.max_cycles,
            deployment=read_payload(args.deployment) if args.deployment else None,
            authorize_execution=args.authorize_execution,
            **({'workflow_profile': workflow_profile} if workflow_profile else {}),
        )
    if args.command == 'scheduler-tick':
        return service.scheduler_tick()
    if args.command == 'work':
        if not isfinite(args.interval) or args.interval <= 0:
            raise ValueError('Worker interval must be positive.')
        return service.work(interval_s=args.interval)
    if args.command == 'takeover':
        return service.takeover(args.task_id, resume=args.resume)
    if args.command == 're-review':
        return service.re_review(args.task_id, args.review_work_order_id, reason=args.reason)
    if args.command == 'knowledge':
        return service.knowledge(args.task_id, query=args.query)
    if args.command in ('knowledge-action', 'learning-action'):
        method = getattr(service, args.command.replace('-', '_'))
        return method(args.task_id, args.action, read_payload(args.payload))
    return getattr(service, args.command.replace('-', '_'))(args.task_id)


def read_payload(path):
    if path is None:
        return {}
    body = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(body, dict):
        raise ValueError('The payload file must contain a JSON object.')
    return body
