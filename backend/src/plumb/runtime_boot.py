"""Shared CLI/API configuration loading before constructing the execution service."""

import os

from plumb.runtime_config import apply_model_config, load_runtime_config
from plumb.wiring import ensure_default_wiring


def _workspace_has_host_only_tools(config) -> bool:
    node = config.compute_node_public()
    has_tools = bool(node and node['dedicated'] and node['authorized'])
    return has_tools or bool(config.research.get('external_services'))


def validate_workspace_transport(workspace, *, explicit_transport=None):
    """Validate --transport / PLUMB_CODEX_TRANSPORT against plumb.json without resolving model credentials or opening SQLite."""
    config = load_runtime_config(workspace)
    has_tools = _workspace_has_host_only_tools(config)
    env_transport = os.environ.get('PLUMB_CODEX_TRANSPORT')
    requested = explicit_transport if explicit_transport is not None else env_transport
    if has_tools and requested == 'exec':
        if explicit_transport == 'exec':
            raise ValueError('Configured lab/service tools require --transport app-server.')
        raise ValueError('Configured lab/service tools require PLUMB_CODEX_TRANSPORT=app-server.')
    return config, has_tools, env_transport


def configure_runtime(workspace, default_transport='app-server', *, explicit_transport=None):
    ensure_default_wiring()
    config, has_tools, env_transport = validate_workspace_transport(
        workspace, explicit_transport=explicit_transport,
    )
    apply_model_config(config)
    if explicit_transport is not None:
        return config, explicit_transport
    if has_tools:
        return config, 'app-server'
    if env_transport in ('exec', 'app-server'):
        return config, env_transport
    return config, default_transport


def terminal_defaults(workspace):
    config = load_runtime_config(workspace)
    if config.source != 'plumb.json':
        return None
    # An existing unified config is authoritative, including an empty local read scope.
    # Falling back here silently redirected remote tasks into stale terminal.json directories.
    return config.terminal_settings()
