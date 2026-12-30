"""Select the transport explicitly; never downgrade a failed persistent thread."""

import os

from plumb.executor.codex import CodexExecutor
from plumb.runtime_env import scoped_runtime_env


def configured_executor(*, default='app-server', transport=None):
    transport = transport if transport is not None else os.environ.get('PLUMB_CODEX_TRANSPORT', default)
    executable = os.environ.get('PLUMB_CODEX_EXECUTABLE', 'codex')
    if transport == 'exec':
        return CodexExecutor(executable=executable)
    if transport == 'app-server':
        from plumb.executor.app_server import AppServerExecutor
        from plumb.contracts.app_server import AppServerPolicy

        return AppServerExecutor(executable=executable, policy=AppServerPolicy.from_env())
    raise ValueError('PLUMB_CODEX_TRANSPORT must be exec or app-server.')


@scoped_runtime_env()
def check_configured_executor(*, profile, dynamic_tools=None, documentation_search=False,
                              default='app-server', workspace=None, workflow='adaptive'):
    """Explicit user-invoked self-check; never called by task retry or normal factory startup."""
    from plumb.executor.capability_probe import probe_capabilities
    from plumb.executor.capability_cli import configured_probe_options
    from types import SimpleNamespace

    args = SimpleNamespace(workspace=workspace, model=None, executable=None, transport=None,
        profile=profile, dynamic_tools=None, documentation_search=documentation_search,
        subagents=False, workflow=workflow)
    options = configured_probe_options(args, default_transport=default)
    if dynamic_tools is not None:
        options['dynamic_tools'] = dynamic_tools
    return probe_capabilities(**options)
